"""Pure tests for organisation-owned email resolution."""
from types import SimpleNamespace

from apps.api import data_crypto
from apps.api.services import email_settings
from apps.api.settings import Settings
from packages.contracts.schemas import EmailSettings


KEY = bytes(range(32)).hex()


def test_org_ciphertext_is_bound_to_organisation_and_never_crosses_fallback(monkeypatch):
    settings = Settings(fmuc_data_key=KEY, fmuc_data_key_kid='active')
    encrypted = data_crypto.encrypt_versioned(
        EmailSettings(smtp_enabled=True, smtp_host='relay.one.test', sender_address='one@example.test').model_dump_json(),
        'organisation:org-one:email-settings', settings)
    row = SimpleNamespace(organisation_id='org-one', encrypted_value=encrypted)
    departments = {
        'department-one': SimpleNamespace(id='department-one', organisation_id='org-one', email_settings={}),
        'department-two': SimpleNamespace(id='department-two', organisation_id='org-two', email_settings={}),
    }

    class DB:
        def get(self, model, key):
            return departments[key]

    monkeypatch.setattr(email_settings, '_row', lambda _db, organisation_id: row if organisation_id == 'org-one' else None)
    one = email_settings.effective(DB(), 'department-one', settings)
    two = email_settings.effective(DB(), 'department-two', settings)
    assert one.sender_address == 'one@example.test'
    assert not two.smtp_enabled


def test_retired_org_key_fails_closed_before_any_sender_fallback(monkeypatch):
    old = bytes(range(32)).hex()
    current = bytes(reversed(range(32))).hex()
    old_settings = Settings(fmuc_data_key=old, fmuc_data_key_kid='old')
    encrypted = data_crypto.encrypt_versioned(
        EmailSettings(smtp_enabled=True, smtp_host='relay.test', sender_address='sender@example.test').model_dump_json(),
        'organisation:org-one:email-settings', old_settings)
    current_settings = Settings(fmuc_data_key=current, fmuc_data_key_kid='current')
    row = SimpleNamespace(organisation_id='org-one', encrypted_value=encrypted)
    department = SimpleNamespace(id='department-one', organisation_id='org-one', email_settings={})
    class DB:
        def get(self, model, key):
            return department
    monkeypatch.setattr(email_settings, '_row', lambda _db, _organisation_id: row)
    try:
        email_settings.effective(DB(), department.id, current_settings)
    except Exception as exc:
        assert getattr(exc, 'code', None) == 'EMAIL_SETTINGS_UNAVAILABLE'
    else:
        raise AssertionError('retired organisation email key must fail closed')
