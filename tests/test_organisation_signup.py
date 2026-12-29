"""Public signup state machine regression coverage."""
from datetime import timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import organisation_signup
from apps.api.services.organisation_signup import request as request_signup
from packages.contracts import schemas as s


def value(**changes):
    data = {"email": "founder@example.test", "display_name": "Avery Founder", "organisation_name": "Synthetic Signup Org",
            "department_name": "Synthetic Signup Team", "timezone": "UTC", "week_start": 1,
            "terms_version": "terms-v1", "privacy_version": "privacy-v1"}
    return s.OrganisationSignupInput(**{**data, **changes})


@pytest.fixture
def signup_platform(request):
    return request.getfixturevalue("platform")


def test_duplicate_request_and_replayed_or_expired_token(signup_platform):
    h = signup_platform
    with transaction(h.app.state.engine, write=True) as db:
        first = request_signup(db, value(), h.settings, "signup-test")
        again = request_signup(db, value(email="FOUNDER@example.test"), h.settings, "signup-test")
        assert again["signup_id"] == first["signup_id"] and again["status"] == "already_pending"
        token = first["verification_token"]
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.OrganisationSignup, first["signup_id"])
        row.token_expires_at = m.now() - timedelta(seconds=1)
        with pytest.raises(Problem) as error:
            organisation_signup.verify(db, token, h.settings, "expired-test")
        assert error.value.code == "SIGNUP_TOKEN_EXPIRED"
        replay = request_signup(db, value(email="replay@example.test"), h.settings, "replay-test")
        replay_row = db.get(m.OrganisationSignup, replay["signup_id"])
        replay_row.token_used_at, replay_row.revision = m.now(), replay_row.revision + 1
        with pytest.raises(Problem) as error:
            organisation_signup.verify(db, replay["verification_token"], h.settings, "replay-test")
        assert error.value.code == "SIGNUP_TOKEN_USED"
    with transaction(h.app.state.engine, write=True) as db:
        with pytest.raises(Problem) as error:
            organisation_signup.verify(db, token, h.settings, "replay-test")
        assert error.value.code == "SIGNUP_TOKEN_EXPIRED"


def test_promotion_is_idempotent_and_records_consents(signup_platform, monkeypatch):
    h = signup_platform
    with transaction(h.app.state.engine, write=True) as db:
        signup = request_signup(db, value(email="second-founder@example.test"), h.settings, "promotion-test")
        row = db.get(m.OrganisationSignup, signup["signup_id"])
        calls = []
        monkeypatch.setattr(organisation_signup, "_bootstrap_admin", lambda *args: calls.append(True))
        first = organisation_signup.promote(db, row, h.settings, "promotion-test")
        second = organisation_signup.promote(db, row, h.settings, "promotion-retry")
        assert first == second and first["status"] == "promoted" and len(calls) == 1
        assert first["organisation_id"] == row.organisation_id
        assert row.terms_version == "terms-v1" and row.privacy_version == "privacy-v1"
