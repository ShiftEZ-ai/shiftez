"""Pure tests for organisation-owned email resolution."""
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
import pytest

from apps.api import data_crypto
from apps.api import models as m
from apps.api.services import email_settings
from apps.api.settings import Settings
from packages.contracts.schemas import EmailSettings
from scripts.manage import reencrypt_email_settings, reencrypt_email_settings_batch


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


def test_bounded_reencryption_advances_and_requires_tenant_context():
    old = bytes(range(32)).hex()
    current = bytes(reversed(range(32))).hex()
    old_settings = Settings(fmuc_data_key=old, fmuc_data_key_kid='old')
    settings = Settings(fmuc_data_key=current, fmuc_data_key_kid='current', fmuc_data_keys=f'old={old}')
    organisation_ids = [f'00000000-0000-0000-0000-00000000000{index}' for index in range(1, 6)]
    engine = create_engine('sqlite://')
    m.Base.metadata.create_all(engine, tables=[m.Organisation.__table__, m.OrganisationEmailSettings.__table__])
    try:
        with Session(engine) as db:
            db.add_all([m.Organisation(id=organisation_id, name=f'Organisation {index}')
                        for index, organisation_id in enumerate(organisation_ids, 1)])
            for index, organisation_id in enumerate(organisation_ids, 1):
                db.add(m.OrganisationEmailSettings(
                    id=f'10000000-0000-0000-0000-00000000000{index}', organisation_id=organisation_id,
                    encrypted_value=data_crypto.encrypt_versioned(
                        f'value-{index}', f'organisation:{organisation_id}:email-settings',
                        old_settings if index < 5 else settings, kid='old' if index < 5 else None),
                    envelope_kid='old' if index < 5 else 'current'))
            db.commit()

            first = reencrypt_email_settings_batch(engine, settings, organisation_ids, 2)
            assert first['processed'] == 2
            rows = list(db.scalars(select(m.OrganisationEmailSettings).order_by(m.OrganisationEmailSettings.id)))
            assert [row.envelope_kid for row in rows] == ['current', 'current', 'old', 'old', 'current']
            db.commit()

            second = reencrypt_email_settings_batch(engine, settings, organisation_ids, 2)
            assert second['processed'] == 2
            rows = list(db.scalars(select(m.OrganisationEmailSettings).order_by(m.OrganisationEmailSettings.id)))
            assert [row.envelope_kid for row in rows] == ['current', 'current', 'current', 'current', 'current']
            assert [data_crypto.decrypt_versioned(row.encrypted_value,
                    f'organisation:{row.organisation_id}:email-settings', settings) for row in rows] == [
                        'value-1', 'value-2', 'value-3', 'value-4', 'value-5']
            db.commit()

            with pytest.raises(RuntimeError, match='organisation context'):
                reencrypt_email_settings(db, settings, None, 1)
    finally:
        engine.dispose()
