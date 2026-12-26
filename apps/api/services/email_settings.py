"""Audited email configuration; credentials stay in deployment secrets."""
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.settings import secret_from_env_alias
from packages.contracts import schemas as s
from . import organisation_settings
from .common import expected


def effective(db, department):
    """Resolve an organisation sender first, retaining department settings as a rollback-safe fallback."""
    if isinstance(department, str):
        department = db.get(m.Department, department)
    organisation = db.get(m.Organisation, department.organisation_id) if department is not None else None
    configured = organisation_settings.effective(db, organisation.id).email_settings if organisation is not None else None
    return s.EmailSettings.model_validate(configured or (department.email_settings if department else {}) or {})


def sender_allowed(config, settings):
    """Departments share the deployment's mail account and private relays, so it decides the addresses they send as."""
    def items(text):
        return {item.strip().rstrip('.').casefold() for item in text.split(',') if item.strip()}
    allowed = items(settings.smtp_sender_allowlist)
    shared = config.smtp_username or config.smtp_host.rstrip('.').casefold() in items(settings.smtp_private_host_allowlist)
    address = (config.sender_address or '').casefold()
    domain = address.rpartition('@')[2]
    return not shared or not allowed or bool({address, domain, '@' + domain} & allowed)


def status(db, actor, settings):
    require_role(actor, 'admin')
    department = db.get(m.Department, actor.department_id)
    config = effective(db, department)
    organisation = db.get(m.Organisation, department.organisation_id)
    def available(suffix):
        try:
            return bool(secret_from_env_alias(suffix))
        except RuntimeError:
            return False
    return {'value': config.model_dump(mode='json'), 'revision': department.revision,
            'organisation_revision': organisation.revision,
            'organisation_configured': organisation_settings.effective(db, organisation.id).email_settings is not None,
            'smtp_password_configured': available('SMTP_PASSWORD'),
            'm365_client_secret_configured': available('M365_CLIENT_SECRET'),
            'data_key_configured': bool(settings.fmuc_data_key)}


def save(db, actor, command, settings):
    require_role(actor, 'admin')
    require(command.target_id == actor.department_id, 'NOT_FOUND', 'Department not found', 404)
    value = s.EmailSettingsInput.model_validate(command.payload)
    require(not value.value.smtp_enabled or sender_allowed(value.value, settings), 'EMAIL_SENDER_NOT_ALLOWED',
            'This installation cannot send from that address. Use an address the operator has approved.', 422)
    department = db.get(m.Department, actor.department_id)
    expected(department, command.expected_revision)
    previous = s.EmailSettings.model_validate(department.email_settings).model_dump(mode='json')
    department.email_settings = value.value.model_dump(mode='json')
    department.revision += 1
    return {'value': department.email_settings, 'revision': department.revision, 'previous_value': previous}
