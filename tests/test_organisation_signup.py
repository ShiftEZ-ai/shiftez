"""Public signup state machine regression coverage."""

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from apps.api import models as m
from apps.api.auth import digest, login_digest
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import organisation_signup
from apps.api.services.organisation_signup import request as request_signup
from packages.contracts import schemas as s
from .api_command_cases import DATA_KEY_ATTR
from .api_security_support import db_digest
from .test_accounts import PASSWORD, anonymous, users_file, with_users_file
from .test_billing_plans import PLAN
from .test_signup_policy import SIGNUP


def value(**changes):
    return s.OrganisationSignupInput(**{**SIGNUP, **changes})


def configure_consent(h):
    h.settings = replace(h.settings, signup_terms_version=SIGNUP["terms_version"],
                         signup_privacy_version=SIGNUP["privacy_version"])


def test_duplicate_request_and_replayed_or_expired_token(h):
    configure_consent(h)
    with transaction(h.app.state.engine, write=True) as db:
        first = request_signup(db, value(), h.settings, "signup-test")
        organisation_signup.record_delivery(db, first["signup_id"], True, h.settings, "signup-test")
        again = request_signup(
            db, value(email="FOUNDER@example.test"), h.settings, "signup-test"
        )
        assert (
            again["signup_id"] == first["signup_id"]
            and again["status"] == "already_pending" and again["verification_token"] is None
        )
        token = first["verification_token"]
        assert token and "signup_verification_token" not in db.info
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.OrganisationSignup, first["signup_id"])
        row.token_expires_at = m.now() - timedelta(seconds=1)
        with pytest.raises(Problem) as error:
            organisation_signup.verify(db, token, h.settings, "expired-test")
        assert error.value.code == "SIGNUP_TOKEN_EXPIRED"
        replay = request_signup(
            db, value(email="replay@example.test"), h.settings, "replay-test"
        )
        replay_row = db.get(m.OrganisationSignup, replay["signup_id"])
        replay_row.token_used_at, replay_row.revision = m.now(), replay_row.revision + 1
        with pytest.raises(Problem) as error:
            organisation_signup.verify(
                db, replay["verification_token"], h.settings, "replay-test"
            )
        assert error.value.code == "SIGNUP_TOKEN_USED"
    with transaction(h.app.state.engine, write=True) as db:
        with pytest.raises(Problem) as error:
            organisation_signup.verify(db, token, h.settings, "replay-test")
        assert error.value.code == "SIGNUP_TOKEN_EXPIRED"


def test_only_one_pending_request_per_normalized_email(h):
    configure_consent(h)
    with transaction(h.app.state.engine, write=True) as db:
        first = request_signup(db, value(), h.settings, "signup-test")
        other = request_signup(db, value(email="other@example.test"), h.settings, "other-test")
        row = db.get(m.OrganisationSignup, first["signup_id"])
        different = db.get(m.OrganisationSignup, other["signup_id"])
        with pytest.raises(IntegrityError), db.begin_nested():
            different.email_normalized = row.email_normalized
            db.flush()
        row.token_expires_at = different.token_expires_at = m.now() - timedelta(seconds=1)
        replacement = request_signup(db, value(email="FOUNDER@example.test"), h.settings, "replace-test")
        assert replacement["signup_id"] != first["signup_id"] and replacement["status"] == "pending"
        assert row.status == "expired" and different.status == "pending"


def test_both_public_routes_are_disabled_even_for_valid_requests(h, tmp_path):
    with_users_file(h, tmp_path)
    configure_consent(h)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        db.add(m.BillingPlan(**PLAN))
        pending = request_signup(db, value(), h.settings, "pending")
        organisation_signup.record_delivery(db, pending["signup_id"], True, h.settings, "pending")
    before = db_digest(engine)
    client = anonymous(h)
    for path, payload in (
        ("/api/signup", value(email="public-founder@example.test").model_dump(mode="json")),
        ("/api/signup/verify", {"token": pending["verification_token"]}),
    ):
        response = client.post(path, json=payload)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "SIGNUP_DISABLED"
        assert "verification_token" not in response.text and pending["verification_token"] not in response.text
        assert "admin_invite_link" not in response.text
    assert db_digest(engine) == before
    assert users_file(h) == {}


@pytest.mark.parametrize("changes", [
    None, {"available": False}, {"trial_days": 0},
    {"trial_days": s.PLAN_FIELD_LIMITS["trial_days"] + 1}, {"limits": {"people": 0}},
], ids=["empty", "disabled", "no-trial", "over-limit", "invalid-terms"])
def test_no_eligible_trial_leaves_token_and_all_provisioning_state_untouched(h, tmp_path, changes):
    with_users_file(h, tmp_path)
    configure_consent(h)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        if changes is not None:
            db.add(m.BillingPlan(**{**PLAN, **changes}))
        pending = request_signup(db, value(), h.settings, "pending")
        organisation_signup.record_delivery(db, pending["signup_id"], True, h.settings, "pending")
    before = db_digest(engine)
    with transaction(engine, write=True) as db:
        # Catch inside the transaction so rollback cannot mask a partial write.
        with pytest.raises(Problem) as error:
            organisation_signup.verify(db, pending["verification_token"], h.settings, "no-trial")
        assert (error.value.status, error.value.code) == (409, "TRIAL_UNAVAILABLE")
        row = db.get(m.OrganisationSignup, pending["signup_id"])
        assert row.status == "pending" and row.token_used_at is None and row.organisation_id is None
        assert "one_time_link" not in db.info
    assert db_digest(engine) == before
    assert users_file(h) == {}
    if changes is None:
        with transaction(engine, write=True) as db:
            db.add(m.BillingPlan(**PLAN))
            result = organisation_signup.verify(db, pending["verification_token"], h.settings, "restored")
            assert result["status"] == "promoted"


def test_promotion_is_idempotent_and_records_consents(h, tmp_path):
    with_users_file(h, tmp_path)
    configure_consent(h)
    with transaction(h.app.state.engine, write=True) as db:
        signup = request_signup(
            db, value(email="second-founder@example.test"), h.settings, "promotion-test"
        )
        row = db.get(m.OrganisationSignup, signup["signup_id"])
        organisation_signup.record_delivery(db, row.id, True, h.settings, "promotion-test")
        days = s.PLAN_FIELD_LIMITS["trial_days"]
        chosen = m.BillingPlan(**{**PLAN, "trial_days": days})
        db.add_all([m.BillingPlan(**{**PLAN, "price_minor": 0, "available": False}),
                    m.BillingPlan(**{**PLAN, "price_minor": 1, "trial_days": 0}),
                    m.BillingPlan(**{**PLAN, "price_minor": PLAN["price_minor"] + 1}), chosen])
        db.flush()
        catalogue = select(m.BillingPlan.__table__).order_by(m.BillingPlan.id)
        before = db.execute(catalogue).all()
        first = organisation_signup.promote(db, row, h.settings, "promotion-test")
        second = organisation_signup.promote(db, row, h.settings, "promotion-retry")
        assert first["status"] == "promoted" and first["admin_invite_link"]
        assert second == {**first, "admin_invite_link": None}
        assert len(users_file(h)) == 1
        assert first["organisation_id"] == row.organisation_id
        assert row.terms_version == "terms-v1" and row.privacy_version == "privacy-v1"
        subscription = db.scalars(
            select(m.OrganisationSubscription).where(
                m.OrganisationSubscription.organisation_id == row.organisation_id
            )
        ).one()
        assert subscription.plan_id == chosen.id and subscription.activated_on is None
        assert subscription.trial_ends_on == subscription.started_on + timedelta(days=days)
        assert subscription.terms["limits"] == PLAN["limits"] and subscription.terms["trial_days"] == days
        assert db.execute(catalogue).all() == before


def test_promoted_signup_without_a_subscription_never_gets_a_new_trial(h):
    configure_consent(h)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        db.add(m.BillingPlan(**PLAN))
        pending = request_signup(db, value(), h.settings, "existing")
        row = db.get(m.OrganisationSignup, pending["signup_id"])
        row.status, row.organisation_id = "promoted", h.seed["organisation_id"]
    before = db_digest(engine)
    with transaction(engine, write=True) as db:
        row = db.get(m.OrganisationSignup, pending["signup_id"])
        result = organisation_signup.promote(db, row, h.settings, "replay")
        assert result["organisation_id"] == h.seed["organisation_id"] and result["admin_invite_link"] is None
        assert db.scalar(select(m.OrganisationSubscription.id).where(
            m.OrganisationSubscription.organisation_id == row.organisation_id)) is None
    assert db_digest(engine) == before


def test_replay_cannot_fall_back_to_another_organisations_department(h):
    configure_consent(h)
    with transaction(h.app.state.engine, write=True) as db:
        pending = request_signup(db, value(), h.settings, "existing")
        row = db.get(m.OrganisationSignup, pending["signup_id"])
        row.status, row.organisation_id = "promoted", m.uid()
        with pytest.raises(Problem) as error:
            organisation_signup.promote(db, row, h.settings, "missing")
        assert (error.value.status, error.value.code) == (503, "SIGNUP_PROVISION_INCOMPLETE")


def test_verification_bootstraps_only_first_admin_and_one_time_invite(h, tmp_path):
    with_users_file(h, tmp_path)
    configure_consent(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.BillingPlan(**PLAN))
        signup = request_signup(db, value(), h.settings, "verify-test")
        organisation_signup.record_delivery(db, signup["signup_id"], True, h.settings, "verify-test")
    with transaction(h.app.state.engine, write=True) as db:
        result = organisation_signup.verify(db, signup["verification_token"], h.settings, "verify-test")
    assert result["status"] == "promoted"
    link = result["admin_invite_link"]
    assert link.startswith(h.settings.public_origin + "/invite/")
    token = link.rsplit("/", 1)[1]
    with transaction(h.app.state.engine, write=True) as db:
        with pytest.raises(Problem) as replay:
            organisation_signup.verify(db, signup["verification_token"], h.settings, "verify-replay")
        assert (replay.value.status, replay.value.code) == (409, "SIGNUP_TOKEN_USED")
        assert db.get(m.OrganisationSignup, signup["signup_id"]).token_used_at is not None
    with transaction(h.app.state.engine) as db:
        account = db.scalars(select(m.Account).where(m.Account.email == value().email)).one()
        username = account.username
        roles = db.execute(select(m.RoleBinding.department_id, m.RoleBinding.role).where(
            m.RoleBinding.identity_id == account.identity_id))
        assert set(roles) == {(result["department_id"], role) for role in ("admin", "installation_admin")}
        invite = db.scalars(select(m.AccountLink).where(m.AccountLink.identity_id == account.identity_id)).one()
        assert invite.purpose == "invite" and invite.token_hash == digest(token)
    assert users_file(h)[username]["disabled"] is True
    client = anonymous(h)
    path = f"/api/account-links/{token}"
    assert client.post(path, json={"password": PASSWORD}).status_code == 200
    assert users_file(h)[username]["disabled"] is False
    assert client.post(path, json={"password": PASSWORD}).status_code == 404


def test_prune_removes_pending_and_already_expired_rows_but_keeps_promoted(
    h,
):
    configure_consent(h)
    with transaction(h.app.state.engine, write=True) as db:
        selected = request_signup(
            db, value(email="prune-selected@example.test"), h.settings, "prune-test"
        )
        already_expired = request_signup(
            db, value(email="prune-existing@example.test"), h.settings, "prune-test"
        )
        selected_row = db.get(m.OrganisationSignup, selected["signup_id"])
        selected_row.token_expires_at = m.now() - timedelta(seconds=1)
        already_expired_row = db.get(m.OrganisationSignup, already_expired["signup_id"])
        already_expired_row.status = "expired"
        already_expired_row.token_expires_at = m.now() - timedelta(seconds=1)
        promoted = request_signup(
            db, value(email="prune-promoted@example.test"), h.settings, "prune-test"
        )
        promoted_row = db.get(m.OrganisationSignup, promoted["signup_id"])
        promoted_row.status = "promoted"
        promoted_row.token_expires_at = m.now() - timedelta(seconds=1)
        db.flush()
        assert organisation_signup.prune_expired(db, settings=h.settings) == 2
        assert db.get(m.OrganisationSignup, selected["signup_id"]) is None
        assert db.get(m.OrganisationSignup, already_expired["signup_id"]) is None
        assert db.get(m.OrganisationSignup, promoted["signup_id"]) is not None

        audits = list(
            db.scalars(
                select(m.OrganisationSignupAudit).where(
                    m.OrganisationSignupAudit.signup_id == selected["signup_id"]
                )
            )
        )
        assert len(audits) == 2 and {audit.email_hash for audit in audits} == {
            login_digest("signup-email:prune-selected@example.test", h.settings)
        }
        assert audits[0].email_hash != digest(
            "signup-email:prune-selected@example.test"
        )
        assert audits[0].email_hash != login_digest(
            "signup-email:prune-selected@example.test",
            replace(h.settings, **{DATA_KEY_ATTR: "01" * 32}),
        )
