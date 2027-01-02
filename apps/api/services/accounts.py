"""Managed sign-in accounts: invitations, one-time password links, password changes, sessions and session limits.

The sign-in itself lives in the environment's sign-in service (apps/api/identity_store.py); the application keeps the
identity, the account (username, email, whether the invitation was accepted) and one-time links, of which only the
SHA-256 of the random token is stored. Admins never set or see a password: they hand the person a link.
Every change is audited (command bus, or an audit event written here for the public link and password endpoints).
"""
import secrets
from datetime import timedelta
from types import SimpleNamespace
from sqlalchemy import case, or_, select, update
from sqlalchemy.exc import IntegrityError
from packages.contracts import schemas as s
from packages.domain.time import aware
from apps.api import models as m
from apps.api.auth import (clear_account_delay, digest, live_session_clause, password_work, reconcile_session_limits, require_permission,
                          require_role, session_event, session_limits)
from apps.api.session_activity import POLICY_HISTORY
from apps.api.errors import Problem, require, unique_violation
from apps.api.identity_store import IdentityStoreError, store_for
from apps.api.serialization import record
from .access import (has_protected_explicit_role, in_department_only, managed_identity_scope, organisation_identities,
                     require_role_change, require_sign_in, require_sign_in_manager, require_unlinked_person)
from .agent_grants import lock_agent_identity, revoke_identity_grants
from .audit_log import record_event, server_only_audit
from .common import expected, history
from .test_classification import write_classification

LOCAL_ISSUER = "local-development"
PENDING = "pending:"  # subject prefix until the first sign-in through the provider binds the real subject


def store(settings):
    found = store_for(settings)
    require(found is not None, "ACCOUNTS_UNAVAILABLE",
            "Account management is not set up in this environment: the sign-in users file (ROTA_IDENTITY_USERS_FILE) "
            "is not configured. Ask the operator.", 409)
    return found


def written(action):
    """Run a users-file change; its errors become a clear, secret-free problem (and roll the transaction back)."""
    try:
        return action()
    except IdentityStoreError as exc:
        raise Problem(503, "SIGN_IN_SERVICE_UNAVAILABLE", str(exc)) from None


def link_url(settings, purpose, token):
    return f"{settings.public_origin}/{'invite' if purpose == 'invite' else 'reset'}/{token}"


def open_links(db, identity_id, purpose=None):
    query = select(m.AccountLink).where(m.AccountLink.identity_id == identity_id, m.AccountLink.used_at.is_(None),
                                        m.AccountLink.revoked_at.is_(None))
    if purpose:
        query = query.where(m.AccountLink.purpose == purpose)
    return [link for link in db.scalars(query) if aware(link.expires_at) > m.now()]


def revoke_links_on_grant(db, identity_id, department_id, role):
    """Another department's admin may no longer reset this sign-in (managed), nor by a link made before the grant."""
    lock_link_account(db, identity_id)
    for link in open_links(db, identity_id):
        if role in s.EXPLICIT_ROLES or link.purpose == "reset" and link.department_id != department_id:
            link.revoked_at, link.revision = m.now(), link.revision + 1


def lock_link_account(db, identity_id):
    # Link writers and acceptance share this row lock, including liveness writes.
    return db.scalar(select(m.Account).where(m.Account.identity_id == identity_id).with_for_update()
                     .execution_options(populate_existing=True))


def issue_link(db, actor, identity_id, purpose, settings):
    """A new one-time link (older open links of the same purpose stop working). The raw token leaves only through
    db.info, so the command bus returns it to the admin once without storing it in the receipt."""
    from .independence import today
    # Future grants also protect credentials: a recovered account could wait for its access to start.
    if has_protected_explicit_role(db, identity_id, today(db, actor.department_id)):
        require_permission(actor, "access.system_roles")
        # Developer access reaches one department: a link would hand over what the sign-in holds in another.
        require(in_department_only(list(db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == identity_id,
            m.RoleBinding.role.in_(s.EXPLICIT_ROLES)))), actor.department_id), "FORBIDDEN",
            "Ask a Developer of the department where this sign-in has protected access", 403)
    account = lock_link_account(db, identity_id)
    require(account is not None, "ACCOUNT_NOT_MANAGED", "This sign-in is not managed by this app", 409)
    if purpose == "invite":
        require(account.accepted_at is None, "ALREADY_ACCEPTED",
                "This invitation was already accepted; send a password reset link instead", 409)
    from .organisation_settings import effective
    chosen = effective(db, actor.organisation_id)
    lasts = {"invite": timedelta(days=chosen.invitation_days), "reset": timedelta(hours=chosen.password_reset_hours)}
    moment = m.now()
    for old in open_links(db, identity_id, purpose):
        old.revoked_at, old.revision = moment, old.revision + 1
    token = secrets.token_urlsafe(32)
    link = m.AccountLink(department_id=actor.department_id, identity_id=identity_id, purpose=purpose,
                         token_hash=digest(token), expires_at=moment + lasts[purpose],
                         created_by=actor.identity_id)
    db.add(link)
    db.flush()
    db.info["one_time_link"] = link_url(settings, purpose, token)
    return {"id": link.id, "purpose": purpose, "expires_at": aware(link.expires_at).isoformat()}


def end_sessions(db, identity_id, keep=None, *, actor=None, correlation_id=None, method=None):
    person_id = lock_agent_identity(db, identity_id)
    moment = m.now()
    scope = [m.Session.identity_id == identity_id, m.Session.revoked.is_(False)]
    if keep:
        scope.append(m.Session.id != keep)
    if method:
        # Sessions from before the method was recorded: an identity the provider issued signs in only through it.
        issued = select(m.Identity.id).where(m.Identity.id == identity_id, m.Identity.issuer != LOCAL_ISSUER).exists()
        scope.append((m.Session.auth_method == method) | (m.Session.auth_method.is_(None) & issued))
    # Count and audit live sessions as before. Fence every targeted credential against in-flight activity.
    live = set(db.scalars(select(m.Session.id).where(*scope, live_session_clause(moment, db=db))))
    ended = list(db.scalars(update(m.Session).where(*scope)
                                  .values(revoked=True, revision=m.Session.revision + 1, expiry_unlimited=False, oidc_id_token=None,
                                        expires_at=case((m.Session.expiry_unlimited.is_(True), moment),
                                                        else_=m.Session.expires_at)).returning(m.Session)))
    counted = 0
    for session in ended:
        if session.id in live:
            session_event(db, session, person_id, "auth.session_revoke",
                          actor_id=actor.identity_id if actor else identity_id, correlation_id=correlation_id)
            counted += 1
    if method:
        return counted  # agents and other sign-in methods keep their own access
    # A retained browser session may start a new connection after revocation. Its pending approvals end here.
    session_ids = select(m.Session.id).where(m.Session.identity_id == identity_id)
    db.execute(update(m.AgentConsent).where(m.AgentConsent.session_id.in_(session_ids),
               m.AgentConsent.used_at.is_(None), m.AgentConsent.expires_at > moment).values(used_at=moment))
    revoke_identity_grants(db, identity_id, actor=actor, correlation_id=correlation_id)
    return counted


def managed(db, actor, identity_id, need_account=True, *, organisation_wide=True):
    """The identity (and account) an admin of this department, or of its whole organisation, may manage."""
    identity = db.scalar(select(m.Identity).where(m.Identity.id == identity_id, organisation_identities(actor)))
    require(identity is not None, "NOT_FOUND", "Sign-in not found", 404)
    require_sign_in(identity)
    bindings = require_sign_in_manager(db, actor, identity_id, organisation_wide=organisation_wide)
    account = db.scalar(select(m.Account).where(m.Account.identity_id == identity_id))
    if need_account:
        require(account is not None, "ACCOUNT_NOT_MANAGED",
                "This sign-in is managed by the identity provider, not by this app", 409)
    return identity, account


def account_command(db, actor, command, settings):
    kind = command.kind
    if kind == "account.end_other_sessions":
        s.Decision.model_validate(command.payload)
        require(command.target_id in (None, actor.identity_id), "FORBIDDEN", "Only your own sessions can be ended", 403)
        return {"identity_id": actor.identity_id,
                "ended": end_sessions(db, actor.identity_id, keep=actor.session_id, actor=actor)}
    require_role(actor, "admin")
    if kind == "account.invite":
        value = s.AccountInvite.model_validate(command.payload)
        try:
            return invite(db, actor, value, settings)
        except Problem as error:
            error.audit_target_label = value.display_name
            raise
    if kind == "account.test_classification":
        value = s.AccountTestClassification.model_validate(command.payload)
        identity, _ = managed(db, actor, command.target_id, need_account=False)
        expected(identity, command.expected_revision)
        previous = write_classification(db, identity, value.is_test)
        if previous != value.is_test:
            identity.revision += 1
            # An author's classification changes what everyone in their departments can read.
            db.execute(update(m.Department).where(or_(m.Department.id == actor.department_id, m.Department.id.in_(
                select(m.RoleBinding.department_id).where(m.RoleBinding.identity_id == identity.id))))
                       .values(catalogue_revision=m.Department.catalogue_revision + 1))
        return {"record": {**record(identity, exclude=("password_hash",)), "is_test": value.is_test},
                "previous_is_test": previous}
    s.Decision.model_validate(command.payload)
    identity, account = managed(db, actor, command.target_id, need_account=kind != "account.end_sessions")
    if kind == "account.end_sessions":
        require(identity.id != actor.identity_id, "OWN_SESSIONS", "Use Sign out to end your own session", 409)
        # Somebody who held a session may also hold a calendar link made in it.
        links = db.execute(update(m.CalendarFeed).where(m.CalendarFeed.identity_id == identity.id,
            m.CalendarFeed.revoked.is_(False)).values(revoked=True, revision=m.CalendarFeed.revision + 1)).rowcount
        return {"record": record(identity, exclude=("password_hash",)),
                "ended": end_sessions(db, identity.id, actor=actor), "calendar_links_ended": links}
    if kind == "account.revoke_invite":
        lock_link_account(db, identity.id)
        links = open_links(db, identity.id, "invite")
        require(bool(links), "NO_OPEN_INVITE", "There is no open invitation to revoke", 409)
        for link in links:
            link.revoked_at, link.revision = m.now(), link.revision + 1
        return {"record": record(identity, exclude=("password_hash",)), "revoked": len(links)}
    require(not identity.disabled, "IDENTITY_DISABLED", "Enable sign-in first", 409)
    if kind == "account.resend":
        require(account.accepted_at is None, "ALREADY_ACCEPTED", "This invitation was already accepted; send a password reset link instead", 409)
        from .organisation_settings import require_invitable
        require_invitable(db, actor.organisation_id, account.email)
        return {"record": record(identity, exclude=("password_hash",)), "link": issue_link(db, actor, identity.id, "invite", settings)}
    if kind == "account.reset_link":
        require(account.accepted_at is not None, "NOT_ACCEPTED", "The invitation has not been accepted yet; resend it instead", 409)
        store(settings)
        return {"record": record(identity, exclude=("password_hash",)), "link": issue_link(db, actor, identity.id, "reset", settings)}
    require(False, "UNKNOWN_COMMAND", "Unknown account command")


def invite(db, actor, value, settings):
    for role in set(value.roles):
        require_role_change(db, actor, role, grant=True)
    users = store(settings)
    from .organisation_settings import require_invitable
    require_invitable(db, actor.organisation_id, value.email)
    from .independence import today
    day = today(db, actor.department_id)
    if value.person_id:
        from .people import picker_person_access
        picker_person_access(db, actor, value.person_id, db.get(m.Organisation, actor.organisation_id), day)
        require_unlinked_person(db, value.person_id)
    # Local passwords are independent of whichever institutional provider is configured later.
    issuer, subject = LOCAL_ISSUER, value.username
    taken = db.scalar(select(m.Account).where(m.Account.username == value.username)) is not None or \
        db.scalar(select(m.Identity).where(m.Identity.issuer == issuer, m.Identity.subject == subject)) is not None
    require(not taken, "USERNAME_TAKEN", "This sign-in name is already taken", 409)
    identity = m.Identity(issuer=issuer, subject=subject, display_name=value.display_name,
                          person_id=value.person_id)
    db.add(identity)
    try:
        db.flush()
    except IntegrityError as exc:
        if unique_violation(exc) == 'identities_issuer_subject_key':
            raise Problem(409, 'USERNAME_TAKEN', 'This sign-in name is already taken') from None
        raise
    if value.is_test:
        write_classification(db, identity, True)
    account = m.Account(identity_id=identity.id, username=value.username, email=value.email)
    db.add(account)
    for role in sorted(set(value.roles)):
        binding = m.RoleBinding(department_id=actor.department_id, identity_id=identity.id, role=role, starts_on=day)
        db.add(binding)
        history(db, actor, "access", binding, value.reason)
    link = issue_link(db, actor, identity.id, "invite", settings)
    pending_options = {"pending_for": owner} if (owner := db.info.get("staff_onboarding")) else {}
    written(lambda: users.create(value.username, value.display_name, value.email, **pending_options))
    return {"record": {**record(identity, exclude=("password_hash",)), "is_test": value.is_test},
            "account": record(account), "link": link}


def session_command(db, actor, command, settings):
    require_role(actor, "admin")
    require(command.target_id == actor.department_id, "NOT_FOUND", "Department not found", 404)
    value = s.SessionSettingsInput.model_validate(command.payload)
    department = db.get(m.Department, actor.department_id)
    expected(department, command.expected_revision)
    agent_limits = {key: getattr(value, key) if key in value.model_fields_set else getattr(department, key)
                    for key in ("agent_idle_days", "agent_max_days")}
    # Validate the effective pair too: inherited values must still fit when both timeouts are finite.
    s.DeploymentSessionSettingsInput(
        idle_minutes=value.idle_minutes if value.idle_minutes is not None else settings.session_idle_minutes,
        max_hours=value.max_hours if value.max_hours is not None else settings.session_hours,
        idle_unlimited=value.idle_unlimited, max_unlimited=value.max_unlimited,
        **{key: val if val is not None else getattr(settings, key) for key, val in agent_limits.items()})
    previous = {"idle_minutes": department.session_idle_minutes, "max_hours": department.session_max_hours,
                "idle_unlimited": department.session_idle_unlimited, "max_unlimited": department.session_max_unlimited,
                **{key: getattr(department, key) for key in agent_limits}}
    old_limits = session_limits(department, settings)
    browser_changed = any(getattr(value, key) != previous[key]
                          for key in ("idle_minutes", "max_hours", "idle_unlimited", "max_unlimited"))
    if browser_changed or any(previous[key] != val for key, val in agent_limits.items()):
        for key, val in agent_limits.items():
            setattr(department, key, val)
        department.session_idle_minutes, department.session_max_hours = value.idle_minutes, value.max_hours
        department.session_idle_unlimited, department.session_max_unlimited = value.idle_unlimited, value.max_unlimited
        department.revision += 1
        if browser_changed:
            reconcile_session_limits(db, department.id, old_limits, session_limits(department, settings))
        history(db, actor, POLICY_HISTORY if browser_changed else "department_agent_sessions", department, value.reason)
    return {"department": record(department), "sessions": session_view(department, settings),
            "previous": previous}


def session_view(department, settings):
    from apps.api.settings import new_department_session_limits
    defaults = new_department_session_limits()
    from .agent_tokens import grant_limits
    idle_days, max_days = grant_limits(department, settings)
    return {"agent_idle_days": idle_days, "agent_max_days": max_days,
            "agent_limits": s.AGENT_GRANT_LIMITS,
            "idle_minutes": department.session_idle_minutes if department.session_idle_minutes is not None else settings.session_idle_minutes,
            "max_hours": department.session_max_hours if department.session_max_hours is not None else settings.session_hours,
            "idle_unlimited": department.session_idle_unlimited, "max_unlimited": department.session_max_unlimited,
            "inherited": {"idle_minutes": department.session_idle_minutes is None,
                          "max_hours": department.session_max_hours is None,
                          "agent_idle_days": department.agent_idle_days is None,
                          "agent_max_days": department.agent_max_days is None},
            "defaults": {"idle_minutes": defaults["session_idle_minutes"] if defaults["session_idle_minutes"] is not None
                                          else settings.session_idle_minutes, "max_hours": defaults["session_max_hours"],
                         "agent_idle_days": settings.agent_idle_days, "agent_max_days": settings.agent_max_days},
            "limits": s.SESSION_LIMITS}


def account_rows(db, identity_ids):
    """Account details for the Access page, by identity id."""
    accounts = {a.identity_id: a for a in db.scalars(select(m.Account).where(m.Account.identity_id.in_(identity_ids)))}
    invites = {}  # latest unused, unrevoked invitation per identity (it may have expired)
    for link in db.scalars(select(m.AccountLink).where(m.AccountLink.identity_id.in_(list(accounts)), m.AccountLink.purpose == "invite",
                                                        m.AccountLink.used_at.is_(None), m.AccountLink.revoked_at.is_(None))):
        invites[link.identity_id] = max(invites.get(link.identity_id, aware(link.expires_at)), aware(link.expires_at))
    moment = m.now()
    return {identity_id: {**record(a, exclude=("id", "revision", "created_at", "identity_id")),
                          "invite_expires_at": invites[identity_id].isoformat() if identity_id in invites else None,
                          "invite_open": identity_id in invites and invites[identity_id] > moment}
            for identity_id, a in accounts.items()}


# Public one-time links -------------------------------------------------------------------------------------------

INVALID = "This link is not valid: it may have expired, been replaced or been used already. Ask your admin for a new one."


def find_link(db, token, *, for_update=False):
    require(isinstance(token, str) and 20 <= len(token) <= 100, "LINK_INVALID", INVALID, 404)
    hashed = digest(token)
    query = select(m.AccountLink).where(m.AccountLink.token_hash == hashed)
    account = None
    if for_update:
        identity_id = db.scalar(query.with_only_columns(m.AccountLink.identity_id).where(
            m.AccountLink.used_at.is_(None), m.AccountLink.revoked_at.is_(None), m.AccountLink.expires_at > m.now()))
        require(identity_id is not None, "LINK_INVALID", INVALID, 404)
        account = lock_link_account(db, identity_id)
    link = db.scalar(query)
    valid = link is not None and secrets.compare_digest(link.token_hash, hashed) and link.used_at is None \
        and link.revoked_at is None and aware(link.expires_at) > m.now()
    require(valid, "LINK_INVALID", INVALID, 404)
    identity = db.get(m.Identity, link.identity_id)
    if not for_update:
        account = db.scalar(select(m.Account).where(m.Account.identity_id == link.identity_id))
    if identity is not None:
        require_sign_in(identity)
    require(identity is not None and account is not None and not identity.disabled, "LINK_INVALID", INVALID, 404)
    require(link.purpose != "invite" or account.accepted_at is None, "LINK_INVALID", INVALID, 404)
    return link, identity, account


def link_info(db, token):
    link, identity, account = find_link(db, token)
    return {"purpose": link.purpose, "display_name": identity.display_name, "username": account.username,
            "expires_at": aware(link.expires_at).isoformat()}


def password_problems(password, account=None, *, settings):
    """Without an account, only the rules that read no account data (the sign-in name check needs the account)."""
    lowered = password.casefold()
    problems = []
    if len(password) < s.PASSWORD_LIMITS["min"]:
        problems.append(f"Use at least {s.PASSWORD_LIMITS['min']} characters")
    if account and lowered in {account.username.casefold(), account.email.casefold(), account.email.split("@")[0].casefold()}:
        problems.append("Do not use your sign-in name or email address as the password")
    if len(set(password)) < 4:
        problems.append("Use more varied characters")
    if digest(lowered) in settings.common_password_hashes:
        problems.append("Choose a different password. This password is too common")
    return problems


@server_only_audit()
def audit(db, department_id, identity_id, action, reason, correlation_id, *, link_id=None, sessions_ended=None):
    # The affected sign-in owns this activity, even when a different organisation issued the invitation.
    actor = SimpleNamespace(department_id=department_id, identity_id=identity_id)
    detail = {}
    if link_id is not None:
        detail["link_id"] = link_id
    if sessions_ended is not None:
        detail["sessions_ended"] = sessions_ended
    record_event(db, actor, action, reason=reason, target_type="identity", target_id=identity_id, detail=detail,
                 correlation_id=correlation_id)


def link_password_checks(account, password, settings):
    problems = password_problems(password, account, settings=settings)
    require(not problems, "PASSWORD_WEAK", "; ".join(problems), 422)
    return store(settings)


def check_link_password(db, token, password, settings):
    """Run acceptance's checks without the account lock, so the caller can hash the password (Argon2 is slow on
    purpose) before acceptance takes that lock. Access changes queued behind it then wait only for the users-file write."""
    link_password_checks(find_link(db, token)[2], password, settings)


@server_only_audit()
def accept_link(db, token, password, settings, correlation_id, *, password_hash):
    """password_hash is hash_password(password), made outside this transaction once check_link_password passed."""
    link, identity, account = find_link(db, token, for_update=True)
    users = link_password_checks(account, password, settings)  # again: the link or account may have changed
    moment = m.now()
    link.used_at, link.revision = moment, link.revision + 1
    for other in open_links(db, identity.id):
        if other.id != link.id:
            other.revoked_at, other.revision = moment, other.revision + 1
    first = account.accepted_at is None
    account.accepted_at = account.accepted_at or moment
    account.password_changed_at, account.revision = moment, account.revision + 1
    ended = end_sessions(db, identity.id, correlation_id=correlation_id)
    clear_account_delay(db, account.username, settings)
    audit(db, link.department_id, identity.id, "account.invite_accepted" if first else "account.password_reset",
          "Invitation accepted; password set" if first else "Password reset with a one-time link",
          correlation_id, link_id=link.id, sessions_ended=ended)
    db.flush()
    written(lambda: users.set_password_hash(account.username, password_hash))  # last: a failure rolls the link back
    return {"accepted": True, "sign_in": "/"}


@server_only_audit()
def change_password(db, actor, value, settings, correlation_id, *, account, password_hash, hash_error=None):
    """password_hash is hash_password(value.new_password), made outside this transaction so access changes queued on
    the account lock never wait for it. It is None when the hash failed (hash_error) or was not made because the checks
    below refuse the change anyway; either way they decide the reply first, as when the hash ran here."""
    require_sign_in(db.get(m.Identity, actor.identity_id))
    require(account is not None and account.identity_id == actor.identity_id, "ACCOUNT_NOT_MANAGED",
            "Your sign-in is managed by your organisation's identity service; change your password there.", 409)
    users = store(settings)
    # Argon2 verification shares sign-in's password-work budget, and never rewrites the stored hash: a later failure
    # here rolls the database back, and the users file must then still hold what it held.
    with password_work():
        verified = written(lambda: users.verify(account.username, value.current_password, rehash=False))
    require(verified, "PASSWORD_INCORRECT", "The current password is not correct", 403)
    problems = password_problems(value.new_password, account, settings=settings)
    if value.new_password == value.current_password:
        problems.append("Choose a password different from the current one")
    require(not problems, "PASSWORD_WEAK", "; ".join(problems), 422)
    account.password_changed_at, account.revision = m.now(), account.revision + 1
    ended = end_sessions(db, actor.identity_id, keep=actor.session_id, actor=actor, correlation_id=correlation_id)
    audit(db, actor.department_id, actor.identity_id, "account.password_change", "Changed own password",
          correlation_id, sessions_ended=ended)
    db.flush()
    if password_hash is None:
        raise hash_error or RuntimeError("The new password was not hashed before the account lock")
    written(lambda: users.set_password_hash(account.username, password_hash))  # last: a failure rolls the change back
    return {"changed": True, "sessions_ended": ended}


# Sign-in through the provider ------------------------------------------------------------------------------------

def bind_first_sign_in(db, settings, subject, username, *, correlation_id=None):
    """An accepted invitation signs in for the first time: bind the provider's real subject to the pending identity.
    The username comes from the configured provider (the one this app manages the users of), never from the browser."""
    identity = db.scalar(select(m.Identity).where(m.Identity.issuer == settings.oidc_issuer,
                                                  m.Identity.subject == PENDING + username))
    account = identity and db.scalar(select(m.Account).where(m.Account.identity_id == identity.id))
    if not account or account.accepted_at is None or account.username != username:
        return None
    identity.subject, identity.revision = subject, identity.revision + 1
    link = db.scalar(select(m.AccountLink).where(m.AccountLink.identity_id == identity.id).order_by(m.AccountLink.created_at.desc(), m.AccountLink.seq.desc()))
    if link:
        audit(db, link.department_id, identity.id, "account.first_sign_in",
              "First sign-in bound the provider's user ID", correlation_id)
    db.flush()
    return identity


def adopt(db, settings, identity, username):
    """A sign-in made before accounts were managed here (for example by the old bootstrap script) becomes manageable
    the next time it signs in, when the sign-in service knows the same username."""
    users = store_for(settings)
    if not users or not username or db.scalar(select(m.Account).where(
            (m.Account.identity_id == identity.id) | (m.Account.username == username))) is not None:
        return
    try:
        entry = users.get(username)
    except IdentityStoreError:
        return
    if entry and not entry.get("disabled"):
        db.add(m.Account(identity_id=identity.id, username=username, email=str(entry.get("email", ""))[:254], accepted_at=m.now()))
