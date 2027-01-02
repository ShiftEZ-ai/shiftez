"""CI exercises the public route, real writers, managed identity file and a synthetic mail boundary."""
from dataclasses import replace
from datetime import datetime, timedelta, UTC
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import digest, login_digest
from apps.api.db import transaction
from apps.api.main import create_app
from apps.api.rate_limit import counter_key
from apps.worker import email_delivery
from packages.contracts import schemas as s
from packages.domain.time import aware
from .clock_support import freeze_clock
from .test_accounts import anonymous, users_file
from .test_billing_plans import PLAN
from .test_signup_policy import PUBLISHED, SIGNUP, configured

REQUEST = "/api/signup"
VERIFY = "/api/signup/verify"
POLICY = "/api/signup/policy"


@pytest.fixture
def signup(h, tmp_path, monkeypatch):
    h.users = tmp_path / "signup-users.yml"
    h.users.write_text('{"users": {}}', encoding="utf-8")
    h.settings = configured(h.settings, identity_users_file=str(h.users))
    monkeypatch.setenv("ROTA_SMTP_HOST", "relay.example.test")
    freeze_clock(monkeypatch, datetime(2026, 1, 5, 12, tzinfo=UTC))
    h.mail = []
    monkeypatch.setattr(email_delivery, "send_smtp", lambda db, delivery, message, *args: h.mail.append(message))

    def client(**changes):
        h.settings = replace(h.settings, **changes)
        h.app = create_app(h.settings, engine=h.app.state.engine)
        return anonymous(h)

    return client


def add_plan(h):
    with transaction(h.app.state.engine, write=True) as db:
        plan = m.BillingPlan(**PLAN)
        db.add(plan)
        db.flush()
        return plan.id


def token_from(h):
    message = h.mail[-1]
    link = urlsplit(message.get_content().splitlines()[-1])
    assert link.geturl().split("#")[0] == h.settings.public_origin + "/verify-email"
    assert not link.query and link.fragment.startswith("token=")
    return parse_qs(link.fragment)["token"][0]


def assert_accepted(response):
    assert response.status_code == 200
    assert response.json() == {"status": "accepted"}


def test_public_policy_is_available_only_with_a_trial_and_complete_configuration(h, signup):
    client = signup()
    assert client.get(POLICY).json() == {"available": False}
    refused = client.post(REQUEST, json=SIGNUP)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "TRIAL_UNAVAILABLE"
    selected = add_plan(h)
    assert client.get(POLICY).json() == PUBLISHED
    add_plan(h)
    for choice in (None, m.uid()):
        client = signup(signup_trial_plan_id=choice)
        assert client.get(POLICY).json() == {"available": False}
        refused = client.post(REQUEST, json=SIGNUP)
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "TRIAL_UNAVAILABLE"
    client = signup(signup_trial_plan_id=selected)
    assert client.get(POLICY).json() == PUBLISHED
    for changes in ({"signup_terms_url": ""}, {"identity_users_file": ""}, {"signup_sender_address": ""}):
        before = h.settings
        client = signup(**changes)
        assert client.get(POLICY).json() == {"available": False}
        assert client.post(REQUEST, json=SIGNUP).status_code == 503
        assert client.post(VERIFY, json={"token": "x" * 32}).status_code == 503
        h.settings = before
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.OrganisationSignup.id)) is None
    assert not h.mail


def test_unusable_identity_lock_blocks_signup_before_reservation_or_mail(h, signup):
    client = signup()
    add_plan(h)
    lock = h.users.with_name(h.users.name + ".lock")
    assert client.get(POLICY).json() == PUBLISHED
    assert not lock.exists()
    lock.mkdir()  # Cannot be opened as the writer's a+b lock, even by root.
    assert client.get(POLICY).json() == {"available": False}
    refused = client.post(REQUEST, json=SIGNUP)
    assert refused.status_code == 503 and refused.json()["error"]["code"] == "SIGNUP_DISABLED"
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.OrganisationSignup.id)) is None
    assert not h.mail and users_file(h) == {}


def test_accepted_only_after_send_no_secret_and_no_second_invite(h, signup, caplog):
    client = signup()
    add_plan(h)
    response = client.post(REQUEST, json=SIGNUP)
    assert_accepted(response)
    token = token_from(h)
    again = anonymous(h).post(REQUEST, json={**SIGNUP, "email": SIGNUP["email"].upper()})
    assert_accepted(again)
    assert again.content == response.content and len(h.mail) == 1
    with transaction(h.app.state.engine) as db:
        row = db.scalars(select(m.OrganisationSignup)).one()
        assert row.status == "pending" and row.email_normalized == SIGNUP["email"]
        expiry = aware(row.token_expires_at)
        assert expiry == m.now() + timedelta(hours=PUBLISHED["verification_hours"])
        assert row.token_hash == digest(token) and token not in repr(vars(row))
        audit = list(db.scalars(select(m.OrganisationSignupAudit)))
        assert {a.signup_id for a in audit} == {row.id}
        assert {a.action for a in audit} == {"requested", "mail_sent"}
        assert token not in repr([vars(a) for a in audit])
        for reply in (response, again):
            headers = str(reply.headers.multi_items())
            for private in (row.id, token, "pending", expiry.isoformat(), expiry.isoformat().replace("+00:00", "Z")):
                assert private not in headers
    verified = client.post(VERIFY, json={"token": token})
    assert verified.status_code == 200 and verified.json()["status"] == "promoted"
    assert verified.json()["admin_invite_link"].startswith(h.settings.public_origin + "/invite/")
    replay = client.post(VERIFY, json={"token": token})
    assert replay.status_code == 409 and replay.json()["error"]["code"] == "SIGNUP_TOKEN_USED"
    assert len(users_file(h)) == 1 and "admin_invite_link" not in replay.text
    assert all(token not in body for body in (response.text, again.text, verified.text, replay.text, caplog.text))


def test_locked_timezone_rejects_before_reservation_or_mail_and_accepts_a_match(h, signup):
    add_plan(h)
    client = signup()
    zone = "Europe/Dublin"
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.InstallationSetting(setting_key="default_timezone", state="locked", value=zone))
    refused = client.post(REQUEST, json=SIGNUP)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "SETTING_LOCKED"
    assert zone not in refused.text and not h.mail and users_file(h) == {}
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.OrganisationSignup.id)) is None
        assert db.scalar(select(m.OrganisationSignupAudit.id)) is None
    matched = {**SIGNUP, "timezone": zone}
    assert_accepted(client.post(REQUEST, json=matched))
    assert_accepted(client.post(REQUEST, json=matched))
    assert len(h.mail) == 1
    assert client.post(VERIFY, json={"token": token_from(h)}).status_code == 200


def test_corrected_signup_replaces_a_link_only_when_its_zone_becomes_disallowed(h, signup):
    add_plan(h)
    client = signup()
    assert_accepted(client.post(REQUEST, json=SIGNUP))
    old = token_from(h)
    changed = {**SIGNUP, "timezone": "Europe/Dublin"}
    assert_accepted(client.post(REQUEST, json=changed))
    assert len(h.mail) == 1
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.InstallationSetting(setting_key="default_timezone", state="locked", value=changed["timezone"]))
    for path, payload in ((VERIFY, {"token": old}), (REQUEST, SIGNUP)):
        refused = client.post(path, json=payload)
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "SETTING_LOCKED"
    assert len(h.mail) == 1 and users_file(h) == {}
    with transaction(h.app.state.engine) as db:
        row = db.scalars(select(m.OrganisationSignup)).one()
        assert row.status == "pending" and row.timezone == SIGNUP["timezone"] and row.token_hash == digest(old)
        assert row.organisation_id is None and row.token_used_at is None
    assert_accepted(client.post(REQUEST, json=changed))
    assert len(h.mail) == 2 and token_from(h) != old
    with transaction(h.app.state.engine) as db:
        previous = db.scalars(select(m.OrganisationSignup).where(m.OrganisationSignup.token_hash == digest(old))).one()
        assert previous.status == "expired" and previous.timezone == SIGNUP["timezone"]
        current = db.scalars(select(m.OrganisationSignup).where(m.OrganisationSignup.status == "pending")).one()
        assert current.timezone == changed["timezone"] and current.token_hash == digest(token_from(h))
    assert client.post(VERIFY, json={"token": old}).status_code == 404
    assert client.post(VERIFY, json={"token": token_from(h)}).status_code == 200


def test_stale_consent_cannot_promote_or_be_silently_refreshed(h, signup):
    add_plan(h)
    client = signup()
    assert client.post(REQUEST, json={**SIGNUP, "accepted_terms": False}).status_code == 422
    first = client.post(REQUEST, json=SIGNUP)
    assert_accepted(first)
    old = token_from(h)
    with transaction(h.app.state.engine) as db:
        first_id = db.scalars(select(m.OrganisationSignup.id)).one()
    client = signup(signup_privacy_version="privacy-v2")
    for path, payload in ((VERIFY, {"token": old}), (REQUEST, SIGNUP)):
        refused = client.post(path, json=payload)
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "SIGNUP_CONSENT_STALE"
    assert users_file(h) == {} and len(h.mail) == 1
    renewed = client.post(REQUEST, json={**SIGNUP, "privacy_version": "privacy-v2"})
    assert_accepted(renewed)
    assert renewed.content == first.content and len(h.mail) == 2
    with transaction(h.app.state.engine) as db:
        previous = db.get(m.OrganisationSignup, first_id)
        assert previous.status == "expired" and aware(previous.token_expires_at) == m.now()
        current = db.scalars(select(m.OrganisationSignup).where(m.OrganisationSignup.status == "pending")).one()
        assert current.id != first_id and current.privacy_version == "privacy-v2"
        assert current.token_hash == digest(token_from(h))
    assert client.post(VERIFY, json={"token": old}).status_code == 404
    assert client.post(VERIFY, json={"token": token_from(h)}).status_code == 200


@pytest.mark.parametrize("change_offer", [False, True], ids=["unchanged-trial", "changed-trial"])
def test_in_flight_and_failed_mail_never_report_success_and_retry_rotates_secret(
    h, signup, monkeypatch, caplog, change_offer,
):
    add_plan(h)
    client = signup()
    overlaps = []

    def sending(db, delivery, message, *args):
        h.mail.append(message)
        if len(h.mail) == 1:
            if change_offer:
                with transaction(h.app.state.engine, write=True) as session:
                    session.scalars(select(m.BillingPlan)).one().price_minor += 1
            # A second request arrives while this one's SMTP call has not returned.
            overlaps.append(anonymous(h).post(REQUEST, json=SIGNUP))
            raise RuntimeError(message.get_content())

    monkeypatch.setattr(email_delivery, "send_smtp", sending)
    first = client.post(REQUEST, json=SIGNUP)
    failed_token = token_from(h)
    early = client.post(REQUEST, json=SIGNUP)
    for response in (first, *overlaps, early):
        assert response.status_code == 503 and response.json()["error"]["code"] == "SIGNUP_DELIVERY_UNAVAILABLE"
        assert failed_token not in response.text
    assert len(overlaps) == len(h.mail) == 1 and failed_token not in caplog.text
    with transaction(h.app.state.engine) as db:
        row = db.scalars(select(m.OrganisationSignup)).one()
        assert row.status == "pending" and row.token_hash == digest(failed_token)
        assert row.trial_terms["price_minor"] == PLAN["price_minor"]
    assert client.post(VERIFY, json={"token": failed_token}).status_code == 503
    freeze_clock(monkeypatch, m.now() + timedelta(seconds=s.EmailSettings().retry_base_seconds))
    retry = client.post(REQUEST, json=SIGNUP)
    assert_accepted(retry)
    assert len(h.mail) == 2 and token_from(h) != failed_token
    assert client.post(VERIFY, json={"token": failed_token}).status_code == 404
    assert client.post(VERIFY, json={"token": token_from(h)}).status_code == 200


@pytest.mark.parametrize(("setting", "changes"), [
    ("signup_address_limit", {"email": "other@example.test", "organisation_name": "Other"}),
    ("signup_email_limit", {"email": SIGNUP["email"].upper(), "organisation_name": "Other"}),
    ("signup_organisation_limit", {"email": "other@example.test", "organisation_name": "synthetic  SIGNUP org"}),
])
def test_signup_throttles_use_keyed_normalized_subjects(h, signup, setting, changes):
    client = signup(**{setting: 1})
    add_plan(h)
    assert client.post(REQUEST, json=SIGNUP).status_code == 200
    assert client.post(REQUEST, json={**SIGNUP, **changes}).status_code == 429
    assert len(h.mail) == 1
    with transaction(h.app.state.engine) as db:
        for scope, subject in (("signup-email", "signup-email:founder@example.test"),
                               ("signup-organisation", "signup-org:synthetic signup org")):
            key, _ = counter_key(scope, login_digest(subject, h.settings), h.settings.signup_window_seconds, m.now())
            assert db.get(m.RateLimit, key) is not None


@pytest.mark.parametrize(("setting", "next_token"), [
    ("signup_verify_address_limit", "b" * 32), ("signup_verify_token_limit", "a" * 32),
])
def test_verification_address_and_token_limits(signup, setting, next_token):
    client = signup(**{setting: 1})
    assert client.post(VERIFY, json={"token": "a" * 32}).status_code == 404
    assert client.post(VERIFY, json={"token": next_token}).status_code == 429
