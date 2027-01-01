"""Audited department email configuration; credentials stay in deployment secrets."""
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import record
from apps.api.settings import env_alias, int_env_alias, secret_from_env_alias
from packages.contracts import schemas as s
from .common import expected


def shared_relay():
    return env_alias('SMTP_HOST', ''), int_env_alias('SMTP_PORT', 587)


def valid_relay(host, port):
    return bool(host) and not any(c.isspace() or c in '/\\@:' or ord(c) < 32 or ord(c) == 127 for c in host) and 1 <= port <= 65535


def deployment_status(settings):
    """Only shared credentials are visible here. Departments can also use their own relay."""
    from apps.api.data_crypto import configured_data_key
    try:
        smtp = bool(secret_from_env_alias('SMTP_PASSWORD', optional=True))
        microsoft = bool(secret_from_env_alias('M365_CLIENT_SECRET', optional=True))
        if smtp and not valid_relay(*shared_relay()):
            return 'degraded'
        if microsoft and not configured_data_key(settings):
            return 'degraded'
        return 'configured' if smtp or microsoft else 'tenant_scoped'
    except (RuntimeError, ValueError):
        return 'degraded'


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


def options(db, actor):
    """What an editor needs to choose how one announcement or event is emailed; no address, host or account."""
    require_role(actor, 'admin', 'coordinator')
    config = s.EmailSettings.model_validate(db.get(m.Department, actor.department_id).email_settings)
    return {'senders': [mode for mode in ('smtp', 'microsoft') if config.sender_enabled(mode)],
            'default_sender': config.default_sender, 'announcement_default': config.announcement_default}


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
    return {'department': record(department), 'value': department.email_settings, 'revision': department.revision, 'previous_value': previous}
