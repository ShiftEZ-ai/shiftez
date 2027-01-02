"""Pure signup boundary tests. All deployment data and transport calls are synthetic."""
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from apps.api.errors import Problem
from apps.api.services import organisation_signup, signup_delivery
from apps.api.settings import Settings
from apps.worker import email_delivery
from packages.contracts import schemas as s


PUBLISHED = {
    "available": True, "terms_version": "terms-v1", "privacy_version": "privacy-v1",
    "terms_url": "https://legal.example.test/terms", "privacy_url": "https://legal.example.test/privacy",
    "week_start": 0, "verification_hours": 12,
}
SIGNUP = {
    "email": "founder@example.test", "display_name": "Avery Founder", "organisation_name": "Synthetic Signup Org",
    "department_name": "Synthetic Signup Team", "timezone": "UTC", "week_start": 1,
    "terms_version": PUBLISHED["terms_version"], "privacy_version": PUBLISHED["privacy_version"],
    "accepted_terms": True, "accepted_privacy": True,
}


def configured(settings, **changes):
    fields = {"signup_" + key: value for key, value in PUBLISHED.items() if key != "available"}
    return replace(settings, **{**fields, "signup_enabled": True,
                                "signup_sender_address": "platform@example.test", **changes})


@pytest.fixture
def platform(monkeypatch, tmp_path):
    monkeypatch.setattr(signup_delivery, "env_alias", lambda key: "relay.example.test")
    monkeypatch.setattr(signup_delivery, "int_env_alias", lambda key, default: default)
    monkeypatch.setattr(signup_delivery, "secret_from_env_alias", lambda key: "")
    users = tmp_path / "users.yml"
    users.write_bytes(b'{"users": {}}')
    return configured(Settings(environment="test", public_origin="https://app.example.test",
                               identity_users_file=str(users)))


@pytest.mark.parametrize("changes", [
    {"signup_enabled": False}, {"signup_terms_version": ""}, {"signup_privacy_version": " "},
    {"signup_terms_url": "javascript:alert(1)"}, {"signup_privacy_url": "http://example.test"},
    {"signup_terms_url": "https://user@example.test"}, {"signup_terms_url": "https://legal.example.test/?x=1"},
    {"signup_week_start": -1}, {"signup_week_start": 7}, {"signup_verification_hours": 0},
    {"signup_verification_hours": 169}, {"signup_email_limit": 0}, {"signup_verify_window_seconds": -1},
    {"signup_sender_address": ""}, {"signup_sender_address": "a,b@example.test"},
    {"signup_smtp_username": "missing-password"}, {"public_origin": "https://app.example.test/path"},
    {"smtp_sender_allowlist": "other.example.test", "smtp_private_host_allowlist": "relay.example.test"},
])
def test_incomplete_policy_is_closed_and_exposes_no_settings(platform, changes):
    settings = replace(platform, **changes)
    assert organisation_signup.policy(None, settings).model_dump(exclude_none=True) == {"available": False}
    with pytest.raises(Problem) as error:
        signup_delivery.configuration(settings)
    assert (error.value.status, error.value.code) == (503, "SIGNUP_DISABLED")


def test_missing_identity_or_relay_and_invalid_store_are_closed(platform, monkeypatch):
    assert not organisation_signup.policy(None, replace(platform, identity_users_file="")).available
    with monkeypatch.context() as patch:
        patch.setattr(signup_delivery, "env_alias", lambda key: "")
        assert not organisation_signup.policy(None, platform).available
    Path(platform.identity_users_file).write_bytes(b'{}')
    assert not organisation_signup.policy(None, platform).available


def assert_store_closed(platform):
    assert Path(platform.identity_users_file).read_bytes() == b'{"users": {}}'
    with pytest.raises(Problem) as error:
        signup_delivery.configuration(platform)
    assert (error.value.status, error.value.code) == (503, "SIGNUP_DISABLED")
    assert error.value.message == "Organisation signup is unavailable"
    assert organisation_signup.policy(None, platform).model_dump(exclude_none=True) == {"available": False}


@pytest.mark.parametrize(("target", "mask"), [
    ("directory", os.W_OK), ("directory", os.X_OK), ("lock", os.R_OK), ("lock", os.W_OK),
])
def test_readable_but_unwritable_store_closes_signup(platform, monkeypatch, target, mask):
    users = Path(platform.identity_users_file)
    denied = users.parent if target == "directory" else users.with_name("users.yml.lock")
    if target == "lock":
        denied.touch()
    access = os.access

    def limited_access(path, mode, **kwargs):
        return False if path == denied and mode & mask else access(path, mode, **kwargs)

    monkeypatch.setattr(os, "access", limited_access)
    assert_store_closed(platform)


@pytest.mark.parametrize("unavailable", [False, True])
def test_read_only_or_unknown_mount_closes_signup(platform, monkeypatch, unavailable):
    def mount_info(path):
        if unavailable:
            raise OSError("synthetic mount diagnostic")
        return SimpleNamespace(f_flag=os.ST_RDONLY)

    monkeypatch.setattr(os, "ST_RDONLY", getattr(os, "ST_RDONLY", 1), raising=False)
    monkeypatch.setattr(os, "statvfs", mount_info, raising=False)
    assert_store_closed(platform)


@pytest.mark.parametrize("existing_lock", [False, True])
def test_readiness_does_not_write_or_need_in_place_file_edits(platform, monkeypatch, existing_lock):
    users = Path(platform.identity_users_file)
    if existing_lock:
        users.with_name("users.yml.lock").touch()
    access = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: False if path == users and mode & os.W_OK else access(path, mode))
    before = set(users.parent.iterdir())
    original = users.stat()
    assert signup_delivery.configuration(platform)[0].model_dump() == PUBLISHED
    assert set(users.parent.iterdir()) == before
    assert users.stat().st_ino == original.st_ino and users.stat().st_mtime_ns == original.st_mtime_ns
    assert users.read_bytes() == b'{"users": {}}'


def test_public_signup_receipt_only_accepts_a_neutral_status():
    receipt = s.OrganisationSignupAccepted
    schema = receipt.model_json_schema(mode="serialization")
    assert set(schema["properties"]) == {"status"}
    assert schema["properties"]["status"]["const"] == "accepted"
    assert schema["required"] == ["status"] and schema["additionalProperties"] is False
    assert receipt(status="accepted").model_dump() == {"status": "accepted"}
    with pytest.raises(ValidationError):
        receipt.model_validate({"status": "accepted", "signup_id": "private"})


@pytest.mark.parametrize("field", ["accepted_terms", "accepted_privacy"])
@pytest.mark.parametrize("bad", [None, False, 1, "true"])
def test_consent_is_required_and_literal(field, bad):
    payload = SIGNUP.copy()
    if bad is None:
        del payload[field]
    else:
        payload[field] = bad
    with pytest.raises(ValidationError):
        s.OrganisationSignupInput.model_validate(payload)


@pytest.mark.parametrize("email", ["one,two@example.test", "one(other)@example.test", "two<one@example.test>"])
def test_ambiguous_envelope_cannot_be_verified(email):
    with pytest.raises(ValidationError):
        s.OrganisationSignupInput.model_validate({**SIGNUP, "email": email})


def test_deployment_sender_only_and_fragment_encoding(platform, monkeypatch, caplog):
    calls = []
    published, mail = signup_delivery.configuration(platform)
    assert published.model_dump() == PUBLISHED
    assert mail.smtp_starttls and mail.smtp_host == "relay.example.test"
    monkeypatch.setattr(email_delivery, "send_smtp", lambda *args: calls.append(args))
    secret = "synthetic ?&/#+%"
    assert signup_delivery.send(SIGNUP["email"], secret, mail, platform)
    (db, recipient, message, config, settings), = calls
    assert db is None and recipient.address == message["To"] == SIGNUP["email"]
    assert config is mail and settings is platform and message["From"] == platform.signup_sender_address
    assert message.get_content().splitlines()[-1] == (
        "https://app.example.test/verify-email#token=synthetic%20%3F%26%2F%23%2B%25")

    def refused(*args):
        raise RuntimeError(secret)

    monkeypatch.setattr(email_delivery, "send_smtp", refused)
    assert not signup_delivery.send(SIGNUP["email"], secret, mail, platform)
    assert secret not in caplog.text
