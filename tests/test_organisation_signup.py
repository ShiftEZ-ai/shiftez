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
from .test_accounts import PASSWORD, anonymous, users_file, with_users_file


def value(**changes):
    data = {
        "email": "founder@example.test",
        "display_name": "Avery Founder",
        "organisation_name": "Synthetic Signup Org",
        "department_name": "Synthetic Signup Team",
        "timezone": "UTC",
        "week_start": 1,
        "terms_version": "terms-v1",
        "privacy_version": "privacy-v1",
    }
    return s.OrganisationSignupInput(**{**data, **changes})


def test_duplicate_request_and_replayed_or_expired_token(h):
    with transaction(h.app.state.engine, write=True) as db:
        first = request_signup(db, value(), h.settings, "signup-test")
        again = request_signup(
            db, value(email="FOUNDER@example.test"), h.settings, "signup-test"
        )
        assert (
            again["signup_id"] == first["signup_id"]
            and again["status"] == "already_pending"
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


def test_public_signup_never_returns_verification_token(h):
    client = anonymous(h)
    response = client.post(
        "/api/signup",
        json=value(email="public-founder@example.test").model_dump(mode="json"),
    )
    assert response.status_code == 200, response.text
    assert response.json().get("verification_token") in (None, "")


def test_promotion_is_idempotent_and_records_consents(h, tmp_path):
    with_users_file(h, tmp_path)
    with transaction(h.app.state.engine, write=True) as db:
        signup = request_signup(
            db, value(email="second-founder@example.test"), h.settings, "promotion-test"
        )
        row = db.get(m.OrganisationSignup, signup["signup_id"])
        first = organisation_signup.promote(db, row, h.settings, "promotion-test")
        second = organisation_signup.promote(db, row, h.settings, "promotion-retry")
        assert first["status"] == "promoted" and first["admin_invite_link"]
        assert second == {**first, "admin_invite_link": None}
        assert len(users_file(h)) == 1
        assert first["organisation_id"] == row.organisation_id
        assert row.terms_version == "terms-v1" and row.privacy_version == "privacy-v1"
        subscription = db.scalar(
            select(m.OrganisationSubscription).where(
                m.OrganisationSubscription.organisation_id == row.organisation_id
            )
        )
        assert (
            subscription is not None
            and subscription.trial_ends_on > subscription.started_on
        )


def test_public_verification_bootstraps_only_first_admin_and_one_time_invite(h, tmp_path):
    with_users_file(h, tmp_path)
    with transaction(h.app.state.engine, write=True) as db:
        signup = request_signup(db, value(), h.settings, "verify-test")
    client = anonymous(h)
    payload = {"token": signup["verification_token"]}
    response = client.post("/api/signup/verify", json=payload)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "promoted"
    link = result["admin_invite_link"]
    assert link.startswith(h.settings.public_origin + "/invite/")
    token = link.rsplit("/", 1)[1]
    replay = client.post("/api/signup/verify", json=payload)
    assert replay.status_code == 409 and replay.json()["error"]["code"] == "SIGNUP_TOKEN_USED"
    with transaction(h.app.state.engine) as db:
        account = db.scalars(select(m.Account).where(m.Account.email == value().email)).one()
        username = account.username
        roles = db.execute(select(m.RoleBinding.department_id, m.RoleBinding.role).where(
            m.RoleBinding.identity_id == account.identity_id))
        assert set(roles) == {(result["department_id"], role) for role in ("admin", "installation_admin")}
        invite = db.scalars(select(m.AccountLink).where(m.AccountLink.identity_id == account.identity_id)).one()
        assert invite.purpose == "invite" and invite.token_hash == digest(token)
    assert users_file(h)[username]["disabled"] is True
    path = f"/api/account-links/{token}"
    assert client.post(path, json={"password": PASSWORD}).status_code == 200
    assert users_file(h)[username]["disabled"] is False
    assert client.post(path, json={"password": PASSWORD}).status_code == 404


def test_prune_removes_pending_and_already_expired_rows_but_keeps_promoted(
    h,
):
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
