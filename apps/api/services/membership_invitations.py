"""One existing sign-in consenting to a first grant in another organisation.

Use one fresh, serialized writer transaction per operation. Authenticate before binding its sole
tenant. The server must supply the destination sign-in check for preview and acceptance. There
is deliberately no default and no HTTP entry point here.
"""
import hmac
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api import auth, models as m
from apps.api.db import bind_organisation
from apps.api.errors import require
from apps.api.settings import Settings
from packages.contracts import schemas as s
from packages.domain.time import aware

from . import access, accounts, audit_log, organisation_settings
from .agent_grants import lock_agent_identity
from .common import history
from .independence import today

Invitation = m.MembershipInvitation
POLICY = s.MEMBERSHIP_INVITATION_POLICY
MethodAllowed = Callable[[Session, m.Session, m.Identity, str, Settings], bool]


def _available(condition):
    require(condition, "INVITATION_UNAVAILABLE", "This invitation is unavailable", 404)


def _session(db, token, csrf, settings):
    actor = auth.session_actor(db, token, csrf, settings)
    # Match password and sign-out lock order. A session can end while waiting for either lock.
    account = accounts.lock_link_account(db, actor.identity_id)
    lock_agent_identity(db, actor.identity_id)
    session = db.scalar(select(m.Session).where(m.Session.id == actor.session_id).with_for_update()
                        .execution_options(populate_existing=True))
    current = auth.session_actor(db, token, csrf, settings)
    _available(session is not None and current.session_id == actor.session_id)
    _available(account is None or account.accepted_at is not None)
    return current, session, account


def _proof(settings, invitation_id, email, identity_id):
    # Different per proposal, even for repeated addresses. Unmatched proposals bind to no possible identity.
    key = auth.purpose_key(settings, b"membership-invitation:v1")
    return hmac.digest(key, f"{invitation_id}:{identity_id or '-'}:{email.casefold()}".encode(), "sha256").hex()


def _recipient_id(db, email):
    # Never pick one of multiple accounts, even if only one of them is currently enabled.
    rows = db.execute(select(m.Account.identity_id, m.Account.accepted_at, m.Identity.disabled)
                      .join(m.Identity, m.Identity.id == m.Account.identity_id)
                      .where(m.Account.email_normalized == email.casefold()).limit(2)).all()
    if len(rows) == 1 and rows[0].accepted_at and not rows[0].disabled:
        return rows[0].identity_id
    return None


def _ordinary(role):
    return role in s.MEMBERSHIP_INVITATION_ROLES and s.ROLE_GRANT_PERMISSIONS.get(role) == POLICY["issue_permission"]


def issue(db, token, csrf, settings, value: s.MembershipInvitationInput):
    actor, _, _ = _session(db, token, csrf, settings)
    auth.require_permission(actor, POLICY["issue_permission"])
    _available(_ordinary(value.role))
    access.require_role_change(db, actor, value.role, grant=True)
    bind_organisation(db, actor.organisation_id)
    organisation_settings.require_invitable(db, actor.organisation_id, value.email)
    policy = organisation_settings.effective(db, actor.organisation_id)
    moment, key = m.now(), m.uid()
    row = Invitation(id=key, organisation_id=actor.organisation_id, department_id=actor.department_id,
                     created_by=actor.identity_id, created_at=moment, role=value.role,
                     recipient_digest=_proof(settings, key, value.email, _recipient_id(db, value.email)),
                     expires_at=moment + timedelta(days=policy.invitation_days))
    db.add(row)
    audit_log.record_event(db, actor, "membership_invitation.issue", target_id=key, reason=value.reason,
                           detail={"role": row.role, "expires_at": row.expires_at.isoformat()})
    return s.MembershipInvitationRef(organisation_id=row.organisation_id, invitation_id=key, expires_at=row.expires_at)


def _decide(row, actor, decision, moment):
    _available(row.decision is None and aware(row.created_at) <= moment < aware(row.expires_at))
    row.decision, row.decided_by, row.decided_at = decision, actor.identity_id, moment
    row.revision += 1


def revoke(db, token, csrf, settings, key: s.MembershipInvitationKey):
    actor, _, _ = _session(db, token, csrf, settings)
    auth.require_permission(actor, POLICY["revoke_permission"])
    _available(key.organisation_id == actor.organisation_id)
    bind_organisation(db, actor.organisation_id)
    row = db.scalar(select(Invitation).where(Invitation.id == key.invitation_id,
                    Invitation.organisation_id == actor.organisation_id,
                    Invitation.department_id == actor.department_id).with_for_update())
    _available(row is not None)
    moment = m.now()
    if row.decision is None and moment < aware(row.expires_at):
        _decide(row, actor, "revoked", moment)
    # Declining is private. A request is acknowledged identically for all terminal states and never removes a role.
    audit_log.record_event(db, actor, "membership_invitation.request_revocation", target_id=row.id,
                           reason="Requested withdrawal of a membership invitation")
    return s.MembershipInvitationResult(status="revocation_requested")


def _recipient(db, token, csrf, settings, key):
    actor, session, account = _session(db, token, csrf, settings)
    _available(account is not None and actor.organisation_id != key.organisation_id)
    # Only this keyed match can select a proposal. The locator by itself confers no authority.
    proof = _proof(settings, key.invitation_id, account.email, actor.identity_id)
    bind_organisation(db, key.organisation_id)
    row = db.scalar(select(Invitation).where(Invitation.organisation_id == key.organisation_id,
                    Invitation.id == key.invitation_id, Invitation.recipient_digest == proof,
                    Invitation.decision.is_(None)).with_for_update().execution_options(populate_existing=True))
    _available(row is not None and aware(row.created_at) <= m.now() < aware(row.expires_at))
    _available(_recipient_id(db, account.email) == actor.identity_id)
    return actor, session, account, row


def decline(db, token, csrf, settings, key: s.MembershipInvitationKey):
    actor, _, _, row = _recipient(db, token, csrf, settings, key)
    # This private row preserves the actor and instant. A destination audit event would name a non-member.
    _decide(row, actor, "declined", m.now())
    return s.MembershipInvitationResult(status="declined")


def _proposal(db, token, csrf, settings, key, method_allowed):
    actor, session, account, row = _recipient(db, token, csrf, settings, key)
    organisation = db.get(m.Organisation, row.organisation_id)
    department = db.get(m.Department, row.department_id)
    _available(organisation is not None and organisation.paused_at is None and department is not None
               and department.organisation_id == organisation.id and _ordinary(row.role))
    policy = organisation_settings.effective(db, organisation.id)
    expires_at = min(aware(row.expires_at), aware(row.created_at) + timedelta(days=policy.invitation_days))
    _available(organisation_settings.invitable(policy.invitation_email_domains, account.email))

    inviter = db.get(m.Identity, row.created_by)
    inviter_account = db.scalar(select(m.Account).filter_by(identity_id=row.created_by))
    roles = auth.current_roles(db, row.created_by, department.id)
    _available(inviter is not None and not inviter.disabled and row.created_by != actor.identity_id
               and (inviter_account is None or inviter_account.accepted_at is not None)
               and roles.intersection(s.PERMISSIONS[POLICY["issue_permission"]]))
    access.require_sign_in(inviter)
    manager = auth.Actor(inviter.id, department.id, organisation.id, inviter.display_name, roles, None, "")
    access.require_role_change(db, manager, row.role, grant=True)

    # This is the first admission only. Existing or historical grants go through the normal
    # grant/restore commands. The account lock fences distinct proposals for the same identity.
    prior = (select(m.RoleBinding.id).join(m.Department, m.Department.id == m.RoleBinding.department_id)
             .where(m.RoleBinding.identity_id == actor.identity_id, m.Department.organisation_id == organisation.id))
    _available(db.scalar(prior.limit(1)) is None)
    identity = db.get(m.Identity, actor.identity_id)
    access.require_sign_in(identity)
    # Never count the proposed grant towards a recovery exception.
    _available(method_allowed(db, session, identity, department.id, settings) is True and m.now() < expires_at)
    return actor, row, organisation, department, expires_at


def preview(db, token, csrf, settings, key: s.MembershipInvitationKey, *, method_allowed: MethodAllowed):
    _, row, organisation, department, expires_at = _proposal(db, token, csrf, settings, key, method_allowed)
    return s.MembershipInvitationPreview(organisation_name=organisation.name, department_name=department.name,
                                         role=row.role, expires_at=expires_at)


def accept(db, token, csrf, settings, key: s.MembershipInvitationKey, *, method_allowed: MethodAllowed):
    actor, row, organisation, department, expires_at = _proposal(db, token, csrf, settings, key, method_allowed)
    moment = m.now()
    _available(moment < expires_at)
    _decide(row, actor, "accepted", moment)
    accounts.revoke_links_on_grant(db, actor.identity_id, department.id, row.role)
    binding = m.RoleBinding(identity_id=actor.identity_id, department_id=department.id, role=row.role,
                            starts_on=today(db, department.id))
    db.add(binding)
    destination = replace(actor, organisation_id=organisation.id, department_id=department.id,
                          roles=frozenset(), person_id=None)
    reason = "Accepted a membership invitation"
    history(db, destination, "access", binding, reason)
    audit_log.record_event(db, destination, "membership_invitation.accept", target_id=row.id, reason=reason,
                           detail={"role": row.role, "binding_id": binding.id})
    return s.MembershipInvitationResult(status="accepted")
