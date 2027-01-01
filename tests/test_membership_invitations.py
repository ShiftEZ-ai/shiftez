"""First admission through a private invitation, independently of password links or session switching."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from apps.api import auth, models as m
from apps.api.db import OrganisationContextError, bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.services import membership_invitations as inv
from apps.api.settings import Settings
from packages.contracts import schemas as s
from packages.domain.time import aware
from . import test_postgres_roles as pg_roles

runtime = pg_roles.runtime
EMAIL = "member@example.test"
REASON = "Synthetic membership"
Invitation = m.MembershipInvitation


def test_contract_requires_one_ordinary_role_and_no_person_or_credentials():
    proposal = {"email": EMAIL, "role": "staff", "reason": REASON}
    for role in s.ROLE_NAMES:
        if role in s.EXPLICIT_ROLES or role == "admin":
            with pytest.raises(ValidationError):
                s.MembershipInvitationInput.model_validate({**proposal, "role": role})
        else:
            assert s.MembershipInvitationInput(**{**proposal, "role": role}).role == role
    for change in ({"person_id": m.uid()}, {"identity_id": m.uid()}, {"password": "invalid"},
                   {"role": None}, {"reason": "x"}, {"email": "invalid"}):
        with pytest.raises(ValidationError):
            s.MembershipInvitationInput.model_validate({**proposal, **change})


def test_private_proof_is_per_invitation_address_and_identity():
    settings, key, identity = Settings(environment="test"), m.uid(), m.uid()
    proof = inv._proof(settings, key, EMAIL, identity)
    assert proof == inv._proof(settings, key, EMAIL.upper(), identity)
    assert proof != inv._proof(settings, key, EMAIL, None)
    assert proof != inv._proof(settings, key, EMAIL, m.uid())
    assert proof != inv._proof(settings, key, "other@example.test", identity)
    assert proof != inv._proof(settings, m.uid(), EMAIL, identity)


def test_decision_is_single_use_and_expiry_is_exclusive():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    actor = auth.Actor(m.uid(), m.uid(), m.uid(), "Member", frozenset(), None, m.uid())
    row = Invitation(created_at=now, expires_at=now + timedelta(days=1), revision=1)
    with pytest.raises(Problem, match="unavailable"):
        inv._decide(row, actor, "accepted", row.expires_at)
    inv._decide(row, actor, "declined", now)
    with pytest.raises(Problem, match="unavailable"):
        inv._decide(row, actor, "accepted", now)
    assert (row.decision, row.decided_by, row.decided_at, row.revision) == ("declined", actor.identity_id, now, 2)


class Scenario:
    def __init__(self, harness):
        self.engine = harness.app.state.engine
        self.settings = harness.settings
        self.org, self.dept = harness.seed["organisation_id"], harness.seed["department_id"]
        self.admin = harness.seed["identities"]["admin"]
        with transaction(self.engine, write=True) as db:
            other = m.Organisation(name="Synthetic source")
            db.add(other)
            db.flush()
            dept = m.Department(organisation_id=other.id, name="Source department")
            person = m.Person(organisation_id=other.id, display_name="Source person")
            db.add_all([dept, person])
            db.flush()
            self.other, self.source, self.person = other.id, dept.id, person.id
            self.sessions = {}
            for name in ("member", "wrong"):
                identity = m.Identity(issuer="local-development", subject=name, display_name=name,
                                      person_id=person.id if name == "member" else None)
                db.add(identity)
                db.flush()
                db.add(m.Account(identity_id=identity.id, username=name, email=f"{name}@example.test",
                                 accepted_at=m.now()))
                db.add(m.RoleBinding(identity_id=identity.id, department_id=dept.id,
                                     role="staff", starts_on=date(2020, 1, 1)))
                db.flush()
                self.sessions[name] = auth.issue_session(db, identity, dept.id, self.settings, method="password")
                if name == "member":
                    self.member = identity.id
                    self.sessions["another"] = auth.issue_session(db, identity, dept.id, self.settings, method="password")
            self.sessions["admin"] = auth.issue_session(db, db.get(m.Identity, self.admin), self.dept,
                                                        self.settings, method="password")
        self.bindings = select(m.RoleBinding).filter_by(identity_id=self.member, department_id=self.dept)

    def policy(self, db, session, identity, department_id, settings):
        # Test the pre-grant policy boundary, including what the checker can actually see.
        assert db.info["rota_organisation_id"] == self.org and settings is self.settings
        assert db.scalar(self.bindings) is None
        return (session.auth_method == "password" and session.identity_id == identity.id == self.member
                and department_id == self.dept)

    def call(self, operation, value, who="member", *, serialize=True, **kwargs):
        session = self.sessions[who]
        if operation in (inv.accept, inv.preview):
            kwargs.setdefault("method_allowed", self.policy)
        with transaction(self.engine, write=True, serialize=serialize) as db:
            return operation(db, session["token"], session["csrf"], self.settings, value, **kwargs)

    def issue(self, email=EMAIL):
        value = s.MembershipInvitationInput(email=email, role="staff", reason=REASON)
        ref = self.call(inv.issue, value, "admin")
        assert set(ref.model_dump()) == {"organisation_id", "invitation_id", "expires_at"}
        assert ref.organisation_id == self.org
        return s.MembershipInvitationKey(organisation_id=self.org, invitation_id=ref.invitation_id)


@pytest.fixture
def scenario(h):
    return Scenario(h)


def test_preview_and_accept_do_not_transfer_a_person_password_or_session(scenario):
    case = scenario
    key = case.issue(EMAIL.upper())
    preview = case.call(inv.preview, key)
    assert preview.role == "staff" and preview.department_name and preview.organisation_name
    assert set(preview.model_dump()) == {"department_name", "organisation_name", "role", "expires_at"}
    with transaction(case.engine, write=True) as db:
        assert db.scalar(case.bindings) is None
        account = db.scalars(select(m.Account).filter_by(identity_id=case.member)).one()
        before = (account.id, account.revision, account.accepted_at, account.password_changed_at)
        link = m.AccountLink(identity_id=case.member, department_id=case.source, created_by=case.member,
                             token_hash=auth.digest(m.uid()), purpose="reset", expires_at=m.now() + timedelta(days=1))
        db.add(link)
        db.flush()
    assert case.call(inv.accept, key).status == "accepted"
    assert case.call(inv.revoke, key, "admin").status == "revocation_requested"
    with pytest.raises(Problem, match="unavailable"):
        case.call(inv.accept, key)
    with transaction(case.engine) as db:
        bind_organisation(db, case.org)
        binding = db.scalars(case.bindings).one()
        assert binding.role == "staff" and not binding.revoked
        row = db.get(Invitation, key.invitation_id)
        assert (row.decision, row.decided_by, aware(row.expires_at)) == ("accepted", case.member, preview.expires_at)
        assert db.get(m.AccountLink, link.id).revoked_at is not None
        assert db.get(m.Identity, case.member).person_id == case.person
        account = db.scalars(select(m.Account).filter_by(identity_id=case.member)).one()
        assert (account.id, account.revision, account.accepted_at, account.password_changed_at) == before
        session = db.get(m.Session, case.sessions["member"]["session_id"])
        assert session.department_id == case.source and not session.revoked
        assert session.csrf_hash == auth.digest(case.sessions["member"]["csrf"])
        assert session.token_hash == auth.digest(case.sessions["member"]["token"])
        event = db.scalars(select(m.AuditEvent).filter_by(target_id=row.id, action="membership_invitation.accept")).one()
        assert (event.actor_id, event.organisation_id, event.department_id) == (case.member, case.org, case.dept)
        assert event.detail == {"role": "staff", "binding_id": binding.id}
        assert db.scalar(select(m.DefinitionHistory.id).filter_by(object_id=binding.id, kind="access"))


def test_audit_failure_rolls_back_grant_and_decision(scenario, monkeypatch):
    case = scenario
    key = case.issue()

    def fail(*args, **kwargs):
        raise RuntimeError("Audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(inv.audit_log, "record_event", fail)
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            case.call(inv.accept, key)
    with transaction(case.engine) as db:
        bind_organisation(db, case.org)
        assert db.get(Invitation, key.invitation_id).decision is None
        assert db.scalar(case.bindings) is None
    assert case.call(inv.accept, key).status == "accepted"


def test_issue_repeat_decline_and_revoke_do_not_disclose_matches(scenario, h):
    case = scenario
    live, duplicate, missing = case.issue(), case.issue(), case.issue("missing@example.test")
    with transaction(case.engine, write=True) as db:
        db.scalar(select(m.Account).filter_by(username="wrong")).email = EMAIL
    ambiguous = case.issue()
    with transaction(case.engine, write=True) as db:
        db.scalar(select(m.Account).filter_by(username="wrong")).email = "wrong@example.test"
    for key, who in ((missing, "member"), (ambiguous, "member"), (live, "wrong")):
        for operation in (inv.preview, inv.decline, inv.accept):
            with pytest.raises(Problem, match="unavailable") as caught:
                case.call(operation, key, who)
            assert caught.value.code == "INVITATION_UNAVAILABLE"
    assert case.call(inv.decline, live).status == "declined"
    for key in (live, duplicate, missing, ambiguous):
        for _ in range(2):
            assert case.call(inv.revoke, key, "admin").status == "revocation_requested"
        with pytest.raises(Problem, match="unavailable"):
            case.call(inv.accept, key)
    with transaction(case.engine) as db:
        bind_organisation(db, case.org)
        assert db.scalar(case.bindings) is None
        rows = db.scalars(select(Invitation)).all()
        assert len({row.recipient_digest for row in rows}) == 4
        declined = db.get(Invitation, live.invitation_id)
        assert (declined.decision, declined.decided_by, declined.revision) == ("declined", case.member, 2)
        assert db.get(Invitation, duplicate.invitation_id).decision == "revoked"
        for row in rows:
            events = db.scalars(select(m.AuditEvent).filter_by(target_id=row.id)).all()
            assert sorted(e.action for e in events) == ["membership_invitation.issue",
                                                       *["membership_invitation.request_revocation"] * 2]
            assert all(e.actor_id == case.admin and set(e.detail) <= {"role", "expires_at"} for e in events)
    audit = h.client("admin").get("/api/audit?group=access")
    assert audit.status_code == 200 and "membership_invitation.issue" in audit.text
    assert all(value not in audit.text for value in (case.member, case.person, EMAIL, declined.recipient_digest))


@pytest.mark.parametrize("change", ["disabled", "revoked", "paused", "domain", "method", "changed_email",
                                    "pending", "expired", "overlap", "source_revoked", "stale_session",
                                    "recipient_disabled", "inviter_pending", "shortened"])
def test_acceptance_rechecks_authority_and_policy_after_preview(scenario, change):
    case = scenario
    key = case.issue()
    assert case.call(inv.preview, key).role == "staff"
    with transaction(case.engine, write=True) as db:
        bind_organisation(db, case.org)
        account = db.scalar(select(m.Account).filter_by(identity_id=case.member))
        if change == "disabled":
            db.get(m.Identity, case.admin).disabled = True
        elif change == "revoked":
            db.execute(update(m.RoleBinding).filter_by(identity_id=case.admin, role="admin").values(revoked=True))
        elif change == "paused":
            db.get(m.Organisation, case.org).paused_at = m.now()
        elif change in ("domain", "shortened"):
            policy = db.scalar(select(m.OrganisationSettings).filter_by(organisation_id=case.org))
            if policy is None:
                policy = m.OrganisationSettings(organisation_id=case.org)
                db.add(policy)
            if change == "domain":
                policy.values = {"invitation_email_domains": ["other.test"]}
            else:
                policy.values = {"invitation_days": 1}
                db.get(Invitation, key.invitation_id).created_at = m.now() - timedelta(days=2)
        elif change == "method":
            db.get(m.Session, case.sessions["member"]["session_id"]).auth_method = "oidc"
        elif change == "changed_email":
            account.email = "changed@example.test"
        elif change == "pending":
            account.accepted_at = None
        elif change == "recipient_disabled":
            db.get(m.Identity, case.member).disabled = True
        elif change == "inviter_pending":
            db.add(m.Account(identity_id=case.admin, username="pending-admin", email="pending@example.test"))
        elif change == "expired":
            row = db.get(Invitation, key.invitation_id)
            row.created_at, row.expires_at = m.now() - timedelta(days=2), m.now() - timedelta(days=1)
        elif change == "overlap":
            db.add(m.RoleBinding(identity_id=case.member, department_id=case.dept, role="staff",
                                 starts_on=m.now().date() + timedelta(days=1)))
        elif change == "source_revoked":
            db.execute(update(m.RoleBinding).filter_by(identity_id=case.member).values(revoked=True))
        else:
            db.get(m.Session, case.sessions["member"]["session_id"]).revoked = True
    with pytest.raises(Problem):
        case.call(inv.accept, key)
    with transaction(case.engine) as db:
        bind_organisation(db, case.org)
        assert db.get(Invitation, key.invitation_id).decision is None
        assert len(db.scalars(case.bindings).all()) == int(change == "overlap")


def test_unauthorised_issuance_missing_policy_csrf_and_rebinding_fail_closed(scenario):
    case = scenario
    with pytest.raises(Problem, match="current role"):
        case.call(inv.issue, s.MembershipInvitationInput(email=EMAIL, role="staff", reason=REASON))
    key = case.issue()
    with pytest.raises(Problem, match="current role"):
        case.call(inv.revoke, key)
    with pytest.raises(Problem, match="unavailable"):
        case.call(inv.accept, key, method_allowed=lambda *_: None)
    with pytest.raises(OrganisationContextError), transaction(case.engine, write=True) as db:
        bind_organisation(db, case.other)
        session = case.sessions["member"]
        inv.accept(db, session["token"], session["csrf"], case.settings, key, method_allowed=case.policy)
    case.sessions["member"]["csrf"] = m.uid()
    with pytest.raises(Problem) as denied:
        case.call(inv.accept, key)
    assert denied.value.code == "CSRF_FAILED"


@pytest.mark.postgres
def test_restricted_role_cannot_cross_tenant_or_forge_department(runtime):
    case = Scenario(runtime)
    key = case.issue()
    for scope in (None, case.other):
        with transaction(case.engine, write=True) as db:
            if scope:
                bind_organisation(db, scope)
            assert db.scalar(select(Invitation.id)) is None
            assert db.execute(update(Invitation).values(role="approver")).rowcount == 0
            with pytest.raises(DBAPIError) as denied, db.begin_nested():
                db.add(Invitation(organisation_id=case.org, department_id=case.dept, created_by=case.admin,
                                  role="staff", recipient_digest="0" * 64, expires_at=m.now() + timedelta(days=1)))
                db.flush()
            assert denied.value.orig.sqlstate == "42501"
    with transaction(case.engine, write=True) as db:
        bind_organisation(db, case.org)
        assert db.scalar(text("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class "
                              "WHERE oid = 'membership_invitations'::regclass"))
        with pytest.raises(IntegrityError) as mismatch, db.begin_nested():
            db.execute(update(Invitation).values(department_id=case.source))
        assert mismatch.value.orig.sqlstate == "23503"
    assert case.call(inv.accept, key).status == "accepted"


@pytest.mark.postgres
@pytest.mark.parametrize("distinct", [False, True])
def test_only_one_grant_under_competing_acceptances(runtime, distinct):
    case = Scenario(runtime)
    key = case.issue()
    second = case.issue() if distinct else key
    start = Barrier(2)

    def attempt(proposal, who):
        start.wait(timeout=10)
        try:
            return case.call(inv.accept, proposal, who, serialize=False).status
        except Problem as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(attempt, key, "member"), pool.submit(attempt, second, "another")]
        assert sorted(f.result() for f in results) == ["INVITATION_UNAVAILABLE", "accepted"]
    with transaction(case.engine) as db:
        bind_organisation(db, case.org)
        assert db.scalars(case.bindings).one().role == "staff"
        assert len(db.scalars(select(Invitation).filter_by(decision="accepted")).all()) == 1
        assert len(db.scalars(select(m.AuditEvent).filter_by(action="membership_invitation.accept")).all()) == 1
