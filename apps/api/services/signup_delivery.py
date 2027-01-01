"""Platform signup mail. Only a committed reservation may reach the transport."""
from email.message import EmailMessage
from types import SimpleNamespace
from urllib.parse import quote

from apps.api.errors import Problem, require
from apps.api.identity_store import store_for
from apps.api.settings import env_alias, int_env_alias, secret_from_env_alias, valid_http_url
from packages.contracts import schemas as s

from .email_settings import sender_allowed


def require_enabled(settings):
    limits = (settings.signup_address_limit, settings.signup_email_limit, settings.signup_organisation_limit,
              settings.signup_window_seconds, settings.signup_verify_address_limit,
              settings.signup_verify_token_limit, settings.signup_verify_window_seconds)
    require(settings.signup_enabled and all(1 <= limit <= 86400 for limit in limits),
            "SIGNUP_DISABLED", "Organisation signup is unavailable", 503)


def configuration(settings):
    """Validate the full deployment boundary without reading a tenant or testing an SMTP connection."""
    require_enabled(settings)
    try:
        policy = s.OrganisationSignupPolicy(
            available=True, terms_version=settings.signup_terms_version, terms_url=settings.signup_terms_url,
            privacy_version=settings.signup_privacy_version, privacy_url=settings.signup_privacy_url,
            week_start=settings.signup_week_start, verification_hours=settings.signup_verification_hours)
        mail = s.EmailSettings(smtp_enabled=True, smtp_host=env_alias("SMTP_HOST"),
                               smtp_port=int_env_alias("SMTP_PORT", 587), smtp_username=settings.signup_smtp_username,
                               sender_address=settings.signup_sender_address, timeout_seconds=5)
        s.signup_mailbox(mail.sender_address)
        identity = store_for(settings)
        if (not identity or not mail.smtp_host or not sender_allowed(mail, settings)
                or not valid_http_url(settings.public_origin, origin_only=True)
                or not all(valid_http_url(url) for url in (policy.terms_url, policy.privacy_url))
                or (mail.smtp_username and not secret_from_env_alias("SMTP_PASSWORD"))):
            raise ValueError
        identity.get("")  # Validate the managed store even when it has no accounts yet.
        return policy, mail
    except (ValueError, RuntimeError):
        raise Problem(503, "SIGNUP_DISABLED", "Organisation signup is unavailable") from None


def send(address, token, config, settings):
    """Return only provider acceptance. Never forward provider diagnostics or the message to logs."""
    from apps.worker.email_delivery import send_smtp

    try:
        message = EmailMessage()
        message["From"] = config.sender_address
        message["To"] = address
        message["Subject"] = "Verify your email address"
        link = settings.public_origin + "/verify-email#token=" + quote(token, safe="")
        message.set_content(f"To finish creating your organisation, verify your email address:\n\n{link}\n")
        send_smtp(None, SimpleNamespace(address=address), message, config, settings)
    except Exception:
        # Even an unexpected transport error can include a recipient or the raw message.
        return False
    return True
