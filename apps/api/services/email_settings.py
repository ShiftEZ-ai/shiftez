"""Audited organisation email configuration with a deployment fallback."""
from datetime import datetime, timezone
import hashlib
import json
import secrets
from sqlalchemy import select
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import Problem, require
from apps.api.serialization import record
from apps.api.data_crypto import configured_data_keys, decrypt_versioned, encrypt_versioned
from apps.api.settings import env_alias, secret_from_env_alias
from packages.contracts import schemas as s
from .common import expected


def sender_allowed(config, settings):
    """Departments share the deployment's mail account and private relays, so it decides the addresses they send as."""
    def items(text):
        return {item.strip().rstrip('.').casefold() for item in text.split(',') if item.strip()}
    allowed = items(settings.smtp_sender_allowlist)
    shared = config.smtp_username or config.smtp_host.rstrip('.').casefold() in items(settings.smtp_private_host_allowlist)
    address = (config.sender_address or '').casefold()
    domain = address.rpartition('@')[2]
    return not shared or not allowed or bool({address, domain, '@' + domain} & allowed)


def _context(organisation_id):
    return f"organisation:{organisation_id}:email-settings"


def _row(db, organisation_id):
    return db.scalar(select(m.OrganisationEmailSettings).where(
        m.OrganisationEmailSettings.organisation_id == organisation_id))


def effective(db, department_id, settings=None):
    """Resolve one department's sender from its organisation, then legacy, then platform defaults."""
    department = db.get(m.Department, department_id)
    require(department is not None, 'NOT_FOUND', 'Department not found', 404)
    row = _row(db, department.organisation_id)
    if row is not None:
        require(settings is not None, 'EMAIL_SETTINGS_UNAVAILABLE', 'Email encryption key is unavailable', 503)
        try:
            return s.EmailSettings.model_validate(json.loads(decrypt_versioned(row.encrypted_value, _context(department.organisation_id), settings)))
        except RuntimeError:
            raise Problem(503, 'EMAIL_SETTINGS_UNAVAILABLE',
                'Organisation email settings are unavailable. Restore the active data key before sending.') from None
    legacy = s.EmailSettings.model_validate(department.email_settings or {})
    if legacy.smtp_enabled or legacy.m365_enabled:
        return legacy
    # An unset organisation uses the deployment sender when one is configured.
    address = env_alias('SMTP_SENDER_ADDRESS', '')
    if address:
        return s.EmailSettings(smtp_enabled=True, smtp_host=env_alias('SMTP_HOST', ''),
            smtp_port=int(env_alias('SMTP_PORT', '587')), smtp_username=env_alias('SMTP_USERNAME', ''),
            sender_name=env_alias('SMTP_SENDER_NAME', 'ShiftEZ'), sender_address=address,
            reply_to=env_alias('SMTP_REPLY_TO', ''))
    return legacy


def verify_domain(db, actor, domain, settings):
    """Create a short-lived DNS verification challenge for the actor's organisation."""
    require(actor.organisation_id, 'FORBIDDEN', 'Organisation context is required', 403)
    require_role(actor, 'admin')
    domain = domain.strip().lower().rstrip('.')
    require(domain and '.' in domain and ' ' not in domain, 'EMAIL_DOMAIN', 'Use a valid mail domain', 422)
    row = _row(db, actor.organisation_id)
    require(row is not None, 'EMAIL_SETTINGS', 'Save organisation email settings first', 409)
    token = secrets.token_urlsafe(24)
    row.domain_verification = {**(row.domain_verification or {}), domain: {
        'status': 'pending', 'challenge_digest': hashlib.sha256(token.encode()).hexdigest(),
        'created_at': datetime.now(timezone.utc).isoformat()}}
    row.revision += 1
    return {'domain': domain, 'challenge': token, 'revision': row.revision}


def mark_domain_verified(db, actor, domain, challenge):
    require(actor.organisation_id, 'FORBIDDEN', 'Organisation context is required', 403)
    require_role(actor, 'admin')
    row = _row(db, actor.organisation_id)
    domain = domain.strip().lower().rstrip('.')
    state = (row.domain_verification or {}).get(domain) if row else None
    require(state and secrets.compare_digest(state.get('challenge_digest', ''), hashlib.sha256(challenge.encode()).hexdigest()),
            'EMAIL_DOMAIN', 'Domain verification challenge is invalid', 422)
    row.domain_verification = {**row.domain_verification, domain: {'status': 'verified', 'verified_at': datetime.now(timezone.utc).isoformat()}}
    row.verified_at = datetime.now(timezone.utc)
    row.revision += 1
    return {'domain': domain, 'verified': True, 'revision': row.revision}


def status(db, actor, settings):
    require_role(actor, 'admin')
    department = db.get(m.Department, actor.department_id)
    config = effective(db, department.id, settings)
    def available(suffix):
        try:
            return bool(secret_from_env_alias(suffix))
        except RuntimeError:
            return False
    return {'value': config.model_dump(mode='json'), 'revision': department.revision,
            'smtp_password_configured': available('SMTP_PASSWORD'),
            'm365_client_secret_configured': available('M365_CLIENT_SECRET'),
            'data_key_configured': bool(settings.fmuc_data_key)}


def options(db, actor, settings=None):
    """What an editor needs to choose how one announcement or event is emailed; no address, host or account."""
    require_role(actor, 'admin', 'coordinator')
    config = effective(db, actor.department_id, settings)
    return {'senders': [mode for mode in ('smtp', 'microsoft') if config.sender_enabled(mode)],
            'default_sender': config.default_sender, 'announcement_default': config.announcement_default}


def save(db, actor, command, settings):
    require_role(actor, 'admin')
    # SMTP credentials and sender identity are organisation-owned once encrypted
    # storage is available. Legacy keyless installations retain their historical
    # department-admin workflow until the deployment key is configured.
    if configured_data_keys(settings) or _row(db, actor.organisation_id) is not None:
        from .organisation_settings import require_editor
        require_editor(db, actor)
    require(command.target_id == actor.department_id, 'NOT_FOUND', 'Department not found', 404)
    value = s.EmailSettingsInput.model_validate(command.payload)
    require(not value.value.smtp_enabled or sender_allowed(value.value, settings), 'EMAIL_SENDER_NOT_ALLOWED',
            'This installation cannot send from that address. Use an address the operator has approved.', 422)
    department = db.get(m.Department, actor.department_id)
    require(department.organisation_id == actor.organisation_id, 'NOT_FOUND', 'Department not found', 404)
    expected(department, command.expected_revision)
    organisation = db.get(m.Organisation, department.organisation_id)
    previous = effective(db, department.id, settings).model_dump(mode='json')
    row = _row(db, organisation.id)
    # Older installations may intentionally run without a data key. Preserve their
    # legacy deployment-only settings until the operator enables encrypted storage.
    if configured_data_keys(settings):
        encrypted = encrypt_versioned(value.value.model_dump_json(), _context(organisation.id), settings)
        if row is None:
            row = m.OrganisationEmailSettings(organisation_id=organisation.id, encrypted_value=encrypted,
                envelope_kid=(getattr(settings, 'fmuc_data_key_kid', 'default') or 'default'))
            db.add(row)
        else:
            row.encrypted_value = encrypted
            row.envelope_kid = getattr(settings, 'fmuc_data_key_kid', 'default') or 'default'
            row.revision += 1
        # Remove the legacy plaintext copy after the encrypted organisation row
        # is durable. Effective reads never consult it while the row exists.
        department.email_settings = {}
    else:
        department.email_settings = value.value.model_dump(mode='json')
    department.revision += 1
    organisation.revision += 1
    return {'department': record(department), 'value': value.value.model_dump(mode='json'), 'revision': department.revision, 'previous_value': previous}
