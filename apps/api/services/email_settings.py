"""Audited department email configuration; credentials stay in deployment secrets."""
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.settings import secret_from_env_alias
from packages.contracts import schemas as s
from .common import expected


def sender_allowed(config, settings):
    """Departments share the deployment's mail account, so the deployment decides the addresses it may send as."""
    allowed = {item.strip().casefold() for item in settings.smtp_sender_allowlist.split(',') if item.strip()}
    address = (config.sender_address or '').casefold()
    return not config.smtp_username or not allowed or address in allowed or '@' + address.rpartition('@')[2] in allowed


def status(db, actor, settings):
    require_role(actor, 'admin')
    department = db.get(m.Department, actor.department_id)
    config = s.EmailSettings.model_validate(department.email_settings)
    def available(suffix):
        try:
            return bool(secret_from_env_alias(suffix))
        except RuntimeError:
            return False
    return {'value': config.model_dump(mode='json'), 'revision': department.revision,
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
