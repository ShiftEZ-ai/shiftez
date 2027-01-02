"""Deployment settings, not coordinator-editable operational policies.

ROTA_WORKER_CLAIM_MAX_DEFER_SECONDS defaults to 20 (range 1..600 seconds).
Once the oldest enabled queued job reaches this age, claiming uses the existing
bounded writer wait before housekeeping; the command write budget still applies.
"""
from dataclasses import dataclass, field
from functools import cached_property
import hmac
import json
from ipaddress import IPv4Address
import os
from pathlib import Path
import re
import stat
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pydantic import TypeAdapter, ValidationError
from .data_crypto import data_key_from_secret  # noqa: F401  the one key parser (GitHub and mailbox secrets)
from packages.contracts.release_version import (
    validate_commit_sha,
    validate_release_version,
)
from packages.contracts.schemas import (AGENT_GRANT_DEFAULTS, ID, BulkSettings, DeploymentSessionSettingsInput, DisplaySettingsInput,
                                        SESSION_IDLE_MINUTES_MIN,
                                        SESSION_IDLE_MINUTES_DEFAULT, SESSION_MAX_HOURS_DEFAULT,
                                        valid_feedback_github_repo)
from packages.domain.time import DEFAULT_TIME_ZONE

# The compose health check allows a two-minute file age; keep configurable worker waits at half that window.
WORKER_IDLE_MAX_SECONDS = 60
# A storage prefix the web client may still read beside its own (ROTA_LEGACY_CLIENT_PREFIX): a safe HTML attribute value.
LEGACY_CLIENT_PREFIX = re.compile(r"[a-z][a-z0-9_-]{1,31}")


def new_department_display_settings() -> dict[str, bool]:
    """A new department stores the default Rules page; departments created before it store none and keep theirs."""
    return {"rule_catalogue": DisplaySettingsInput.model_fields["rule_catalogue"].default}


def new_department_timezone(value: str | None = None) -> str:
    """Resolve the initial installation timezone before any department is created."""
    timezone = os.getenv("ROTA_DEFAULT_TIMEZONE", DEFAULT_TIME_ZONE) if value is None else value
    try:
        if len(timezone) > 80:
            raise ValueError
        ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError):
        raise RuntimeError("ROTA_DEFAULT_TIMEZONE or --timezone must name a valid IANA timezone") from None
    return timezone


def new_department_session_limits() -> dict[str, int | None]:
    """New-department defaults only; existing NULLs retain Settings' legacy fallback.

    Explicit deployment values still take precedence. No migration backfills customer settings.
    """
    try:
        hours = int(os.getenv("ROTA_SESSION_HOURS", str(SESSION_MAX_HOURS_DEFAULT)))
        # A shorter explicit maximum also bounds the implicit idle default; explicit idle values stay exact.
        value = DeploymentSessionSettingsInput(
            idle_minutes=int(os.getenv("ROTA_SESSION_IDLE_MINUTES", str(min(SESSION_IDLE_MINUTES_DEFAULT, hours * 60)))),
            max_hours=hours)
    except (ValueError, ValidationError):
        raise RuntimeError("ROTA_SESSION_IDLE_MINUTES / ROTA_SESSION_HOURS: invalid new-department session defaults") from None
    # Legacy 1–4 minute operator values stay inherited: they cannot be stored as new admin overrides.
    return {"session_idle_minutes": value.idle_minutes if value.idle_minutes >= SESSION_IDLE_MINUTES_MIN else None,
            "session_max_hours": value.max_hours}


MAX_SECRET_BYTES = 16_384
COMMON_PASSWORDS_FILE = "ROTA_COMMON_PASSWORDS_FILE"
NEUTRAL_ENV_PREFIX = "ROTA_"
_ASCII_INT = re.compile(r"[+-]?[0-9]+")


def env_alias_names(suffix: str) -> tuple[str, str]:
    """Return (neutral_name, legacy_name) for a transitioning deployment variable."""
    # Imported here so callers of environment_from_env (the score-check child) need only apps/ and packages/.
    from scripts.system_command import LEGACY_PREFIX
    return NEUTRAL_ENV_PREFIX + suffix, f"{LEGACY_PREFIX.upper()}_{suffix}"


def _same_text(first: str, second: str) -> bool:
    return hmac.compare_digest(first.encode("utf-8"), second.encode("utf-8"))


def env_alias(suffix: str, default: str = "", *, strip: bool = False) -> str:
    """Read a neutral environment variable with legacy fallback, rejecting conflicting aliases."""
    neutral, legacy = env_alias_names(suffix)
    has_neutral = neutral in os.environ
    has_legacy = legacy in os.environ
    if not has_neutral and not has_legacy:
        return default
    if has_neutral and has_legacy:
        neutral_value = os.environ[neutral].strip() if strip else os.environ[neutral]
        legacy_value = os.environ[legacy].strip() if strip else os.environ[legacy]
        if not _same_text(neutral_value, legacy_value):
            raise RuntimeError(f"Conflicting values for {neutral} and its legacy alias")
        return neutral_value
    raw = os.environ[neutral] if has_neutral else os.environ[legacy]
    return raw.strip() if strip else raw


def _parse_int_env(name: str, raw: str) -> int:
    if not _ASCII_INT.fullmatch(raw):
        raise ValueError(f"{name} must be an integer")
    return int(raw)


def int_env_alias(suffix: str, default: int) -> int:
    """Read a neutral integer environment variable with legacy fallback, rejecting conflicts."""
    neutral, legacy = env_alias_names(suffix)
    has_neutral = neutral in os.environ
    has_legacy = legacy in os.environ
    if not has_neutral and not has_legacy:
        return default
    if has_neutral and has_legacy:
        neutral_value = _parse_int_env(neutral, os.environ[neutral])
        legacy_value = _parse_int_env(neutral, os.environ[legacy])
        if neutral_value != legacy_value:
            raise RuntimeError(f"Conflicting values for {neutral} and its legacy alias")
        return neutral_value
    raw = os.environ[neutral] if has_neutral else os.environ[legacy]
    return _parse_int_env(neutral, raw)


def _parse_bool_env(name: str, raw: str) -> bool:
    if raw == "true":
        return True
    if raw == "false":
        return False
    raise RuntimeError(f"{name} must be 'true' or 'false'")


def bool_env_alias(suffix: str, default: bool = False) -> bool:
    """Read a neutral boolean environment variable with legacy fallback, rejecting conflicts."""
    neutral, legacy = env_alias_names(suffix)
    has_neutral = neutral in os.environ
    has_legacy = legacy in os.environ
    if not has_neutral and not has_legacy:
        return default
    if has_neutral and has_legacy:
        neutral_value = _parse_bool_env(neutral, os.environ[neutral])
        legacy_value = _parse_bool_env(neutral, os.environ[legacy])
        if neutral_value != legacy_value:
            raise RuntimeError(f"Conflicting values for {neutral} and its legacy alias")
        return neutral_value
    raw = os.environ[neutral] if has_neutral else os.environ[legacy]
    return _parse_bool_env(neutral, raw)


def quota_policy_limit() -> int:
    from packages.domain.quotas import MAX_POLICIES
    raw = os.getenv("ROTA_MAX_QUOTA_POLICIES")
    if raw is None:
        return MAX_POLICIES
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError("ROTA_MAX_QUOTA_POLICIES must be an integer from 1 to 2000") from None
    if not 1 <= value <= 2000:
        raise RuntimeError("ROTA_MAX_QUOTA_POLICIES must be an integer from 1 to 2000")
    return value


def secret_from_env(name: str, default: str = "", *, optional: bool = False) -> str:
    """Read an explicitly selected mounted secret; never silently override a value.

    The supported deployment is Linux. No-follow/nonblocking opens prevent a
    symlink or pipe from masquerading as a secret. The file stays out of logs.
    """
    file_key = name + "_FILE"
    if file_key not in os.environ:
        return os.getenv(name, default)
    if name in os.environ:
        raise RuntimeError(f"Set either {name} or {file_key}, never both")
    path = Path(os.environ[file_key])
    if not path.is_absolute():
        raise RuntimeError(f"{file_key} must name an absolute regular file")
    descriptor = None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SECRET_BYTES:
            raise ValueError("Invalid secret file")
        if optional and info.st_size == 0:
            return default
        if environment_from_env() == "production" and info.st_mode & 0o007:
            raise ValueError("Secret file is accessible to other users")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = None
            raw = stream.read(MAX_SECRET_BYTES + 1)
        if len(raw) > MAX_SECRET_BYTES:
            raise ValueError("Oversized secret")
        value = raw.decode("utf-8")
        if value.endswith("\n"):
            value = value[:-1].removesuffix("\r")
        if optional and not value:
            return default
        if not value or any(c in value for c in ("\n", "\r", "\x00")):
            raise ValueError("Empty or multiline secret")
        return value
    except (OSError, UnicodeError, ValueError, AttributeError) as error:
        if optional and isinstance(error, FileNotFoundError):
            return default
        raise RuntimeError(f"{file_key} must be a readable, bounded, single-line regular file with protected production permissions") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def secret_from_env_alias(suffix: str, default: str = "", *, optional: bool = False) -> str:
    """Read a neutral secret (direct or _FILE) with legacy fallback, rejecting conflicts and mixed sources."""
    neutral, legacy = env_alias_names(suffix)
    neutral_file = neutral + "_FILE"
    legacy_file = legacy + "_FILE"
    has_neutral = neutral in os.environ
    has_neutral_file = neutral_file in os.environ
    has_legacy = legacy in os.environ
    has_legacy_file = legacy_file in os.environ
    has_direct = has_neutral or has_legacy
    has_file = has_neutral_file or has_legacy_file
    if not has_direct and not has_file:
        return default
    if has_direct and has_file:
        raise RuntimeError(f"Set either {neutral} or {neutral_file}, never both")
    if has_direct:
        if has_neutral and has_legacy:
            neutral_value = secret_from_env(neutral, default, optional=optional)
            legacy_value = secret_from_env(legacy, default, optional=optional)
            if not _same_text(neutral_value, legacy_value):
                raise RuntimeError(f"Conflicting values for {neutral} and its legacy alias")
            return neutral_value
        return secret_from_env(neutral if has_neutral else legacy, default, optional=optional)
    if has_neutral_file and has_legacy_file:
        neutral_value = secret_from_env(neutral, default, optional=optional)
        legacy_value = secret_from_env(legacy, default, optional=optional)
        if not _same_text(neutral_value, legacy_value):
            raise RuntimeError(f"Conflicting values for {neutral_file} and its legacy alias")
        return neutral_value
    return secret_from_env(neutral if has_neutral_file else legacy, default, optional=optional)


def validate_runtime_env_aliases() -> None:
    """Validate runtime-read env aliases at startup and preflight so conflicts and unsafe files fail closed."""
    secret_from_env_alias("M365_CLIENT_SECRET", optional=True)
    smtp_password = secret_from_env_alias("SMTP_PASSWORD", optional=True)
    env_alias("SMTP_HOST", "")
    neutral_port, legacy_port = env_alias_names("SMTP_PORT")
    port_present = [name for name in (neutral_port, legacy_port) if name in os.environ]
    if smtp_password or len(port_present) == 2 or any(os.environ[name] != "" for name in port_present):
        int_env_alias("SMTP_PORT", 587)
    env_alias("HEARTBEAT_APP_URL", "")


def environment_from_env() -> str:
    """ROTA_ENV, failing safe: unset means production (managed passwords or institutional sign-in, strict checks).
    Development and tests opt out explicitly with ROTA_ENV=development or ROTA_ENV=test."""
    return os.getenv("ROTA_ENV") or "production"


def deployment_from_env(environment: str) -> str:
    """ROTA_DEPLOYMENT names the deployment for the footer and the test-department provisioning guard.
    Authentication security follows ROTA_ENV. DEV runs ROTA_ENV=production for strict checks and sets
    ROTA_DEPLOYMENT=dev. Unset, it follows ROTA_ENV, so production defaults refuse test-department creation."""
    return os.getenv("ROTA_DEPLOYMENT", "").strip().lower() or environment


TEST_ONLY_FLAGS = ("ROTA_ALLOW_DISPOSABLE_TEST_DB", "ROTA_ALLOW_TEST_ROLES")


def refuse_test_flags(environment: str) -> None:
    """Test fixtures create/drop schemas and cluster roles under these flags; production must never carry them."""
    present = [name for name in TEST_ONLY_FLAGS if os.getenv(name)]
    if environment == "production" and present:
        raise RuntimeError(f"{', '.join(present)} authorise destructive test fixtures and are refused in production; unset them")


def valid_http_url(value: str, *, origin_only: bool = False) -> bool:
    """No credentials, fragments, query strings, whitespace or ambiguous ports."""
    try:
        parsed = urlparse(value)
        return bool(value and not any(c.isspace() or ord(c) < 32 for c in value)
            and "\\" not in value and parsed.scheme in {"http", "https"}
            and parsed.hostname and parsed.username is None and parsed.password is None
            and "?" not in value and "#" not in value and not parsed.params
            and (not origin_only or not parsed.path) and (parsed.port is None or 1 <= parsed.port <= 65535))
    except ValueError:
        return False


def password_login_enabled(settings):
    return settings.environment != "production" or bool(settings.identity_users_file)


@dataclass(frozen=True)
class Settings:
    environment: str = "development"
    deployment: str = "development"  # Footer identity; test-department creation also checks this deployment.
    publish_test_people_only: bool = False
    database_url: str = field(default="sqlite:///./var/rota.db", repr=False)
    sqlite_synchronous: Literal["FULL", "NORMAL", "OFF"] = "FULL"
    public_origin: str = "http://127.0.0.1:8000"
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = field(default="", repr=False)
    oidc_redirect_uri: str = ""
    oidc_allowed_hosts: str = ""
    forwarded_allow_ips: str = ""  # The API trusts only its resolved edge container's exact peer.
    generation_engine: str = "cp_sat"
    generation_resume_days: int = 7
    # Local 150-person/526-session comparison completed each phase within 54.2s; rounded up with 25% margin.
    # shortcut: synthetic timing is provisional; re-measure through the app once the Golden department exists on DEV.
    feasibility_second_pass_seconds: int = 70
    proposal_subset_search_percent: int = 20
    static_cache_seconds: int = 31_536_000
    static_precompressed: bool = True
    session_hours: int = 8  # legacy fallback for existing NULL departments; new departments use explicit 480/24
    session_idle_minutes: int = 60  # preserve inherited values; see new_department_session_limits
    identity_users_file: str = ""  # Rota-managed password file; compatible with existing Authelia volumes.
    common_passwords_file: str = field(default="", repr=False)
    password_login_enabled: bool = False  # Deprecated deployment flag; runtime selection lives in the environment DB.
    password_login_progressive_delay: bool = True
    password_login_account_limit: int = 8  # Progressive account burst; fixed-mode failure cap.
    password_login_pair_limit: int = 40
    password_login_address_limit: int = 3000  # Shared organisation NAT spray backstop; account admission also spans addresses.
    password_login_window_seconds: int = 900
    password_login_audit_retention_days: int = 30
    rate_agent_person_per_minute: int = 60
    rate_agent_department_per_minute: int = 600
    agent_call_retention_days: int = 90
    max_body_bytes: int = 2_000_000
    command_lock_timeout_ms: int = 3_000
    command_statement_timeout_ms: int = 30_000
    # PostgreSQL connection default, so a runaway read cannot hold a pooled connection or snapshot indefinitely.
    # Write transactions set their own limits; migrations opt out (make_engine long_statements). 0 keeps the server's.
    read_statement_timeout_ms: int = 30_000
    command_write_budget_ms: int = 120_000
    command_lock_diagnostic_timeout_ms: int = 500
    # Keep pg_locks scans visible during a storm without running one per timed-out request.
    command_lock_diagnostic_interval_seconds: int = 1
    # Interactive catalogue-impact preview only; a larger forward scope returns exact totals and partial=true, never a refusal.
    catalogue_preview_max_workspaces: int = 40
    catalogue_preview_max_sessions: int = 5000
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout_seconds: int = 5
    # Cap waiting serialized writers per process before DB pool checkout so reads and /health/ready stay served.
    db_max_waiting_writers: int = 6
    db_idle_tx_timeout_minutes: int = 5  # 0 disables the PostgreSQL idle-transaction default.
    # Catalogue fragments are large JSON strings; keep a measured, configurable per-process bound.
    catalogue_cache_entries: int = 256
    # Request-scoped verified baseline payloads; evicted entries are rehydrated without re-verifying.
    verified_baseline_cache_entries: int = 4
    # A concurrent read may wait briefly for a shared catalogue build, never for the
    # whole build.  A cold caller gets a retryable response instead of occupying a
    # request worker for minutes.
    # shortcut: 60 seconds is a generous default; tighten it after measured build times justify the margin.
    catalogue_build_wait_seconds: int = 60
    # Memory safety bounds; losing history requests a full refresh instead of dropping changes.
    live_history_size: int = 128
    live_history_topics: int = 1024  # for each organisation
    workspace_read_max_days: int = 92
    workspace_read_page_size: int = 500
    # Measured 540-session read baseline is <256 MiB; reclaim above twice that.
    memory_reclaim_threshold_mb: int = 512  # Reclaim once RSS grows this much since the last reclaim; 0 disables.
    # Abuse ceilings far above normal use; 0 disables one. Commands/exports per identity per minute, feeds per hour.
    rate_commands_per_minute: int = 120
    # JSON mapping owned by the deployment.  X-Application selects a key, and
    # unknown applications fall back to default.  Callers cannot select a tier.
    public_api_application_tiers: str = '{"default": 120}'
    signup_enabled: bool = False
    signup_terms_version: str = ""
    signup_terms_url: str = ""
    signup_privacy_version: str = ""
    signup_privacy_url: str = ""
    signup_sender_address: str = ""
    signup_smtp_username: str = ""
    signup_week_start: int = 6
    signup_address_limit: int = 10
    signup_email_limit: int = 5
    signup_organisation_limit: int = 10
    signup_window_seconds: int = 3600
    signup_verify_address_limit: int = 30
    signup_verify_token_limit: int = 10
    signup_verify_window_seconds: int = 900
    signup_verification_hours: int = 24
    signup_trial_plan_id: str | None = None
    agent_access_enabled: bool = False
    agent_clients_file: str = ""
    agent_client_hosts: str = ""
    agent_access_minutes: int = 10
    agent_idle_days: int = AGENT_GRANT_DEFAULTS["idle_days"]
    agent_max_days: int = AGENT_GRANT_DEFAULTS["max_days"]
    rate_agent_authorize_identity_per_minute: int = 20
    rate_agent_authorize_peer_per_minute: int = 30
    rate_agent_authorize_deployment_per_minute: int = 600
    rate_agent_token_client_per_minute: int = 30
    rate_agent_token_identity_per_minute: int = 30
    rate_agent_token_peer_per_minute: int = 30
    rate_agent_token_deployment_per_minute: int = 600
    rate_agent_metadata_host_per_minute: int = 10
    rate_agent_metadata_peer_per_minute: int = 20
    rate_agent_metadata_deployment_per_minute: int = 120
    bulk_max_items: int = 10000
    bulk_direct_max: int = 50
    bulk_staged_days: int = 14
    rate_bulk_preview_per_minute: int = 30
    bulk_resolve_max: int = 50000
    bulk_page_size: int = 200
    bulk_chunk_size: int = 250
    bulk_async_threshold: int = 1000
    rate_exports_per_minute: int = 30
    rate_feed_per_hour: int = 60
    rate_feed_address_per_hour: int = 3000  # calendar services (and a reverse proxy) share addresses across many feeds
    feedback_github_token: str = field(default="", repr=False)
    feedback_github_repo: str = ""
    fmuc_data_key: str = field(default="", repr=False)
    vapid_private_key: str = field(default="", repr=False)
    vapid_draining_keys: str = field(default="", repr=False)
    vapid_key_id: str = ""
    vapid_subject: str = ""
    push_acceptance_max_age_days: int = 30
    # Legacy generation-run supersession history is scanned off-writer in bounded passes.
    worker_supersession_interval_seconds: int = 60
    worker_supersession_workspaces: int = 50
    worker_supersession_batch_size: int = 200
    worker_supersession_retry_max_seconds: int = 600
    worker_heartbeat_max_age_seconds: int = 180
    smtp_private_host_allowlist: str = ""
    smtp_sender_allowlist: str = ""  # addresses or domains the deployment's mail account and private relays may send as; empty: any
    worker_poll_seconds: int = 2
    worker_claim_max_defer_seconds: int = 20
    worker_interactive_slots: int = 2
    worker_long_solve_slots: int = 1
    worker_cpu_cap: int = 8
    # Notification dispatch has a tighter fallback than solver/job polling; PostgreSQL LISTEN wakes it first.
    worker_notification_poll_seconds: int = 1
    worker_idle_max_seconds: int = 30  # Keep below the compose health-check window with margin.
    worker_projection_retry_seconds: int = 300
    worker_projection_retry_max_seconds: int = 3600
    worker_batch_size: int = 200
    worker_email_max_per_pass: int = 10
    worker_email_budget_seconds: int = 5
    monitor_events_per_minute: int = 60
    status_directory: str = "/data/status"
    # Optional runtime release identity (CalVer/SemVer id and 40-hex commit SHA).
    release_id: str = ""
    release_commit: str = ""
    # Internal scrape token. An unset token keeps the endpoint disabled rather than exposing process telemetry.
    metrics_token: str = field(default="", repr=False)
    worker_metrics_port: int = 0
    # The storage prefix of the previous web bundle while a deployment's tabs move off it (issue 1269); empty after.
    legacy_client_prefix: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        validate_runtime_env_aliases()
        return cls(
            generation_engine=os.getenv("ROTA_GENERATION_ENGINE", cls.generation_engine),
            static_precompressed=os.getenv('ROTA_STATIC_PRECOMPRESSED', 'true') == 'true',
            environment=environment_from_env(),
            deployment=deployment_from_env(environment_from_env()),
            publish_test_people_only=bool_env_alias("PUBLISH_TEST_PEOPLE_ONLY", default=False),
            database_url=secret_from_env("DATABASE_URL", "sqlite:///./var/rota.db"),
            sqlite_synchronous=os.getenv("ROTA_SQLITE_SYNCHRONOUS", cls.sqlite_synchronous),
            public_origin=os.getenv("PUBLIC_ORIGIN", "http://127.0.0.1:8000").rstrip("/"),
            oidc_issuer=os.getenv("OIDC_ISSUER", "").rstrip("/"),
            oidc_client_id=os.getenv("OIDC_CLIENT_ID", ""),
            oidc_client_secret=secret_from_env("OIDC_CLIENT_SECRET"),
            oidc_redirect_uri=os.getenv("OIDC_REDIRECT_URI", ""),
            oidc_allowed_hosts=os.getenv("OIDC_ALLOWED_HOSTS", ""),
            agent_access_enabled=os.getenv("ROTA_AGENT_ACCESS_ENABLED", "false") == "true",
            public_api_application_tiers=os.getenv("ROTA_PUBLIC_API_APPLICATION_TIERS", cls.public_api_application_tiers),
            signup_trial_plan_id=os.getenv("ROTA_SIGNUP_TRIAL_PLAN_ID"),
            agent_clients_file=os.getenv("ROTA_AGENT_CLIENTS_FILE", ""),
            agent_client_hosts=os.getenv("ROTA_AGENT_CLIENT_HOSTS", ""),
            forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", ""),
            identity_users_file=os.getenv("ROTA_IDENTITY_USERS_FILE", ""),
            common_passwords_file=os.getenv(COMMON_PASSWORDS_FILE, ""),
            password_login_enabled=os.getenv("ROTA_PASSWORD_LOGIN_ENABLED", "false") == "true",
            password_login_progressive_delay=os.getenv("ROTA_PASSWORD_LOGIN_PROGRESSIVE_DELAY", "true") == "true",
            signup_enabled=bool_env_alias("SIGNUP_ENABLED"),
            **{name: os.getenv("ROTA_" + name.upper(), "").strip() for name in (
                "signup_terms_version", "signup_terms_url", "signup_privacy_version",
                "signup_privacy_url", "signup_sender_address", "signup_smtp_username")},
            smtp_private_host_allowlist=env_alias("SMTP_PRIVATE_HOST_ALLOWLIST", ""),
            smtp_sender_allowlist=env_alias("SMTP_SENDER_ALLOWLIST", ""),
            feedback_github_token=secret_from_env("FEEDBACK_GITHUB_TOKEN", optional=True),
            feedback_github_repo=os.getenv("FEEDBACK_GITHUB_REPO", "").strip(),
            fmuc_data_key=secret_from_env_alias("DATA_KEY", optional=True),
            vapid_private_key=secret_from_env_alias("VAPID_PRIVATE_KEY", optional=True),
            vapid_draining_keys=secret_from_env_alias("VAPID_DRAINING_KEYS", optional=True),
            vapid_key_id=env_alias("VAPID_KEY_ID", "", strip=True),
            vapid_subject=env_alias("VAPID_SUBJECT", "", strip=True),
            worker_heartbeat_max_age_seconds=int_env_alias("WORKER_HEARTBEAT_MAX_AGE_SECONDS", 180),
            worker_email_max_per_pass=int_env_alias("WORKER_EMAIL_MAX_PER_PASS", 10),
            worker_email_budget_seconds=int_env_alias("WORKER_EMAIL_BUDGET_SECONDS", 5),
            monitor_events_per_minute=int_env_alias("MONITOR_EVENTS_PER_MINUTE", 60),
            status_directory=env_alias("STATUS_DIRECTORY", "/data/status"),
            release_id=os.getenv("SHIFTEZ_RELEASE_ID", "").strip(),
            release_commit=os.getenv("SHIFTEZ_RELEASE_COMMIT", "").strip(),
            metrics_token=secret_from_env("METRICS_TOKEN", optional=True),
            worker_metrics_port=int_env_alias("WORKER_METRICS_PORT", 0),
            legacy_client_prefix=os.getenv("ROTA_LEGACY_CLIENT_PREFIX", "").strip(),
            **{name: int(os.getenv("ROTA_" + name.upper(), getattr(cls, name)))
               for name in ("session_idle_minutes", "session_hours", "rate_commands_per_minute", "rate_exports_per_minute",
                            "agent_access_minutes", "agent_idle_days", "agent_max_days",
                            "rate_agent_authorize_identity_per_minute", "rate_agent_authorize_peer_per_minute",
                            "rate_agent_authorize_deployment_per_minute", "rate_agent_token_client_per_minute",
                            "rate_agent_token_identity_per_minute", "rate_agent_token_peer_per_minute",
                            "rate_agent_token_deployment_per_minute", "rate_agent_metadata_host_per_minute",
                            "rate_agent_metadata_peer_per_minute", "rate_agent_metadata_deployment_per_minute",
                            "rate_feed_per_hour", "rate_feed_address_per_hour",
                            "bulk_max_items", "bulk_direct_max", "bulk_staged_days", "rate_bulk_preview_per_minute",
                            "bulk_resolve_max", "bulk_page_size", "bulk_chunk_size", "bulk_async_threshold",
                            "generation_resume_days", "push_acceptance_max_age_days", "feasibility_second_pass_seconds", "proposal_subset_search_percent",
                            "static_cache_seconds", "worker_poll_seconds", "worker_claim_max_defer_seconds", "worker_notification_poll_seconds", "worker_idle_max_seconds", "worker_batch_size",
                            "worker_projection_retry_seconds", "worker_projection_retry_max_seconds",
                            "worker_interactive_slots", "worker_long_solve_slots", "worker_cpu_cap",
                            "worker_supersession_interval_seconds", "worker_supersession_workspaces", "worker_supersession_batch_size",
                            "worker_supersession_retry_max_seconds",
                            "password_login_account_limit", "password_login_pair_limit", "password_login_address_limit", "password_login_window_seconds", "password_login_audit_retention_days",
                            "signup_verification_hours", "signup_week_start", "signup_address_limit",
                            "signup_email_limit", "signup_organisation_limit", "signup_window_seconds",
                            "signup_verify_address_limit", "signup_verify_token_limit", "signup_verify_window_seconds",
                            "rate_agent_person_per_minute", "rate_agent_department_per_minute", "agent_call_retention_days",
                            "command_lock_timeout_ms", "command_statement_timeout_ms", "read_statement_timeout_ms", "command_write_budget_ms", "command_lock_diagnostic_timeout_ms", "command_lock_diagnostic_interval_seconds",
                            "db_pool_timeout_seconds", "db_pool_size", "db_max_overflow", "db_max_waiting_writers",
                            "db_idle_tx_timeout_minutes", "catalogue_cache_entries", "verified_baseline_cache_entries", "catalogue_build_wait_seconds", "memory_reclaim_threshold_mb",
                            "live_history_size", "live_history_topics",
                            "workspace_read_max_days", "workspace_read_page_size",
                            "catalogue_preview_max_workspaces", "catalogue_preview_max_sessions")},
        )

    @cached_property
    def common_password_hashes(self) -> frozenset[str]:
        """Load the mounted list once per API settings instance."""
        if not self.common_passwords_file:
            if self.environment == "production":
                raise RuntimeError(f"{COMMON_PASSWORDS_FILE} is required in production")
            return frozenset()
        path = Path(self.common_passwords_file)
        hashes = set()
        try:
            if not path.is_absolute() or not path.is_file():
                raise ValueError()
            with path.open(encoding="ascii") as stream:
                for number, line in enumerate(stream, start=1):
                    value = line.rstrip("\n")
                    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
                        raise RuntimeError(f"{COMMON_PASSWORDS_FILE} must contain a SHA-256 hash on line {number}")
                    hashes.add(value.lower())
        except UnicodeError:
            raise RuntimeError(f"{COMMON_PASSWORDS_FILE} must contain ASCII SHA-256 hashes") from None
        except (OSError, ValueError):
            raise RuntimeError(f"{COMMON_PASSWORDS_FILE} must name a readable regular file by its absolute path") from None
        if not hashes:
            raise RuntimeError(f"{COMMON_PASSWORDS_FILE} must contain at least one SHA-256 hash")
        return frozenset(hashes)

    def check_sqlite_synchronous(self) -> None:
        if self.sqlite_synchronous not in {"FULL", "NORMAL", "OFF"}:
            raise RuntimeError("ROTA_SQLITE_SYNCHRONOUS must be FULL, NORMAL or OFF")
        if self.sqlite_synchronous == "OFF" and os.getenv("ROTA_ALLOW_DISPOSABLE_TEST_DB") != "yes":
            raise RuntimeError("ROTA_SQLITE_SYNCHRONOUS=OFF requires ROTA_ALLOW_DISPOSABLE_TEST_DB=yes for a disposable test database")

    @property
    def worker_cpus_per_long_solve(self) -> int:
        return (self.worker_cpu_cap - self.worker_interactive_slots) // self.worker_long_solve_slots

    def check(self, *, require_authentication: bool = True, require_proxy: bool = False) -> None:
        if self.signup_trial_plan_id is not None:
            try:
                TypeAdapter(ID).validate_python(self.signup_trial_plan_id, strict=True)
            except ValidationError:
                raise RuntimeError("ROTA_SIGNUP_TRIAL_PLAN_ID must be a plan UUID or unset") from None
        if self.database_url.startswith("sqlite"):
            self.check_sqlite_synchronous()
        if self.legacy_client_prefix and (not LEGACY_CLIENT_PREFIX.fullmatch(self.legacy_client_prefix)
                                          or self.legacy_client_prefix == "rota"):
            raise RuntimeError("ROTA_LEGACY_CLIENT_PREFIX must be 2 to 32 lowercase letters, digits, _ or -, start with a "
                               "letter and differ from rota")
        try:
            public_tiers = json.loads(self.public_api_application_tiers)
        except (TypeError, ValueError):
            raise RuntimeError("ROTA_PUBLIC_API_APPLICATION_TIERS must be a JSON object") from None
        if (not isinstance(public_tiers, dict) or not public_tiers or "default" not in public_tiers
                or any(not isinstance(name, str) or not name.isascii() or not name or len(name) > 64
                       or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000_000
                       for name, limit in public_tiers.items())):
            raise RuntimeError("ROTA_PUBLIC_API_APPLICATION_TIERS must map short ASCII names to limits from 1 to 1000000")
        if self.release_id:
            try:
                validate_release_version(self.release_id)
            except ValueError:
                raise RuntimeError(
                    "SHIFTEZ_RELEASE_ID must be a valid SemVer or CalVer version"
                ) from None
        if self.release_commit:
            try:
                validate_commit_sha(self.release_commit)
            except ValueError:
                raise RuntimeError(
                    "SHIFTEZ_RELEASE_COMMIT must be a 40-character hex commit SHA"
                ) from None
        if not 1 <= self.feasibility_second_pass_seconds <= 600:
            raise RuntimeError('ROTA_FEASIBILITY_SECOND_PASS_SECONDS must be from 1 to 600')
        if not 1 <= self.proposal_subset_search_percent <= 99:
            raise RuntimeError('ROTA_PROPOSAL_SUBSET_SEARCH_PERCENT must be from 1 to 99')
        if not 1 <= self.worker_poll_seconds <= self.worker_idle_max_seconds <= WORKER_IDLE_MAX_SECONDS:
            raise RuntimeError('Worker polling must be positive and leave margin below the container liveness window')
        if not 1 <= self.worker_claim_max_defer_seconds <= 600:
            raise RuntimeError('ROTA_WORKER_CLAIM_MAX_DEFER_SECONDS must be from 1 to 600')
        if (min(self.worker_interactive_slots, self.worker_long_solve_slots) < 1
                or self.worker_interactive_slots + self.worker_long_solve_slots > self.worker_cpu_cap):
            raise RuntimeError('ROTA_WORKER_INTERACTIVE_SLOTS and ROTA_WORKER_LONG_SOLVE_SLOTS must both be '
                               'positive and fit within ROTA_WORKER_CPU_CAP')
        if not 1 <= self.worker_notification_poll_seconds <= self.worker_idle_max_seconds:
            raise RuntimeError('ROTA_WORKER_NOTIFICATION_POLL_SECONDS must be between one second and the worker idle interval')
        if not self.worker_idle_max_seconds <= self.worker_projection_retry_seconds <= self.worker_projection_retry_max_seconds <= 86400:
            raise RuntimeError('Projection retry delays must be between the worker idle interval and one day')
        if not 1 <= self.worker_batch_size <= 10000:
            raise RuntimeError('ROTA_WORKER_BATCH_SIZE must be from 1 to 10000')
        if not 1 <= self.worker_supersession_interval_seconds <= 86400:
            raise RuntimeError('ROTA_WORKER_SUPERSESSION_INTERVAL_SECONDS must be from 1 to 86400')
        if not 1 <= self.worker_supersession_workspaces <= 10000:
            raise RuntimeError('ROTA_WORKER_SUPERSESSION_WORKSPACES must be from 1 to 10000')
        if not 1 <= self.worker_supersession_batch_size <= 10000:
            raise RuntimeError('ROTA_WORKER_SUPERSESSION_BATCH_SIZE must be from 1 to 10000')
        if not self.worker_supersession_interval_seconds <= self.worker_supersession_retry_max_seconds <= 86400:
            raise RuntimeError('ROTA_WORKER_SUPERSESSION_RETRY_MAX_SECONDS must be at least the interval and at most 86400')
        if self.static_cache_seconds < 0:
            raise RuntimeError('ROTA_STATIC_CACHE_SECONDS must be nonnegative (0 disables immutable caching)')
        try:
            BulkSettings.model_validate({key: getattr(self, key) for key in BulkSettings.model_fields})
        except ValidationError as exc:
            raise RuntimeError("Invalid bulk limits: " + exc.errors()[0]["msg"]) from None
        quota_policy_limit()
        data_key_from_secret(self.fmuc_data_key)
        if self.vapid_private_key and (not self.vapid_key_id or not self.vapid_subject):
            raise RuntimeError("FMUC_VAPID_KEY_ID and FMUC_VAPID_SUBJECT are required with FMUC_VAPID_PRIVATE_KEY")
        if not 1 <= self.push_acceptance_max_age_days <= 365:
            raise RuntimeError("ROTA_PUSH_ACCEPTANCE_MAX_AGE_DAYS must be from 1 to 365")
        if not 1 <= self.worker_heartbeat_max_age_seconds <= 86400:
            raise RuntimeError("FMUC_WORKER_HEARTBEAT_MAX_AGE_SECONDS must be from 1 to 86400")
        if not 1 <= self.worker_email_max_per_pass <= 10000:
            raise RuntimeError("FMUC_WORKER_EMAIL_MAX_PER_PASS must be from 1 to 10000")
        if not 1 <= self.worker_email_budget_seconds <= 60:
            raise RuntimeError("FMUC_WORKER_EMAIL_BUDGET_SECONDS must be from 1 to 60")
        if not 1 <= self.monitor_events_per_minute <= 10000:
            raise RuntimeError("FMUC_MONITOR_EVENTS_PER_MINUTE must be from 1 to 10000")
        if not (Path(self.status_directory).is_absolute() or self.status_directory.startswith("/")):
            raise RuntimeError("FMUC_STATUS_DIRECTORY must be an absolute directory")
        if self.memory_reclaim_threshold_mb < 0:
            raise RuntimeError("ROTA_MEMORY_RECLAIM_THRESHOLD_MB must be non-negative")
        for name, minimum, maximum in (("db_pool_size", 1, 100),
                                        ("db_max_overflow", 0, 100),
                                        ("db_max_waiting_writers", 1, 100),
                                        ("catalogue_cache_entries", 1, 4096),
                                        ("verified_baseline_cache_entries", 1, 4096),
                                        ("catalogue_build_wait_seconds", 1, 600),
                                        ("live_history_size", 1, 4096),
                                        ("live_history_topics", 1, 16384),
                                        ("workspace_read_max_days", 1, 366),
                                        ("workspace_read_page_size", 1, 10000),
                                        ("catalogue_preview_max_workspaces", 0, 100_000),
                                        ("catalogue_preview_max_sessions", 0, 10_000_000)):
            if not minimum <= getattr(self, name) <= maximum:
                raise RuntimeError(f"ROTA_{name.upper()} must be from {minimum} to {maximum}")
        for name in ("command_lock_timeout_ms", "command_statement_timeout_ms", "command_write_budget_ms", "db_pool_timeout_seconds"):
            ceiling = 2_147_483_647 // 1000 if name == "db_pool_timeout_seconds" else 2_147_483_647
            if not 1 <= getattr(self, name) <= ceiling:
                raise RuntimeError(f"ROTA_{name.upper()} must be from 1 to {ceiling}")
        if not 0 <= self.read_statement_timeout_ms <= 2_147_483_647:
            raise RuntimeError("ROTA_READ_STATEMENT_TIMEOUT_MS must be from 0 to 2147483647")
        if not 1 <= self.command_lock_diagnostic_timeout_ms <= 5000:
            raise RuntimeError("ROTA_COMMAND_LOCK_DIAGNOSTIC_TIMEOUT_MS must be from 1 to 5000")
        if not 1 <= self.command_lock_diagnostic_interval_seconds <= 3600:
            raise RuntimeError("ROTA_COMMAND_LOCK_DIAGNOSTIC_INTERVAL_SECONDS must be from 1 to 3600")
        if not 0 <= self.db_idle_tx_timeout_minutes <= 2_147_483_647 // 60_000:
            raise RuntimeError("ROTA_DB_IDLE_TX_TIMEOUT_MINUTES must be from 0 to 35791")
        for name, minimum, maximum in (("password_login_account_limit", 1, 1000), ("password_login_pair_limit", 1, 1000),
                                       ("password_login_address_limit", 1, 100000),
                                       ("password_login_window_seconds", 60, 86400), ("password_login_audit_retention_days", 30, 3650),
                                       ("agent_call_retention_days", 30, 3650),
                                       ("generation_resume_days", 1, 365)):
            if not minimum <= getattr(self, name) <= maximum:
                raise RuntimeError(f"ROTA_{name.upper()} must be from {minimum} to {maximum}")
        if self.feedback_github_repo and not valid_feedback_github_repo(self.feedback_github_repo):
            raise RuntimeError("FEEDBACK_GITHUB_REPO must name owner/repository")
        if self.feedback_github_token and not self.feedback_github_repo:
            raise RuntimeError("FEEDBACK_GITHUB_TOKEN requires FEEDBACK_GITHUB_REPO")
        if self.generation_engine not in {"legacy", "cp_sat"}:
            raise RuntimeError("ROTA_GENERATION_ENGINE must be legacy or cp_sat")
        if self.environment not in {"development", "test", "production"}:
            raise RuntimeError("ROTA_ENV must be development, test or production")
        if not 0 <= self.worker_metrics_port <= 65535 or (self.worker_metrics_port and not self.metrics_token):
            raise RuntimeError("ROTA_WORKER_METRICS_PORT must be 0 (off) or 1..65535 with METRICS_TOKEN")
        if self.metrics_token and len(self.metrics_token) < 32:
            raise RuntimeError("METRICS_TOKEN must be at least 32 characters when configured")
        if self.deployment == "production" and self.publish_test_people_only:
            raise RuntimeError("FMUC_PUBLISH_TEST_PEOPLE_ONLY must be absent in production")
        refuse_test_flags(self.environment)
        try:
            DeploymentSessionSettingsInput(idle_minutes=self.session_idle_minutes, max_hours=self.session_hours,
                                           agent_idle_days=self.agent_idle_days, agent_max_days=self.agent_max_days)
        except ValidationError as exc:
            error = exc.errors()[0]
            variables = {("idle_minutes",): "ROTA_SESSION_IDLE_MINUTES", ("max_hours",): "ROTA_SESSION_HOURS",
                         ("agent_idle_days",): "ROTA_AGENT_IDLE_DAYS", ("agent_max_days",): "ROTA_AGENT_MAX_DAYS"}
            names = variables.get(error["loc"], " / ".join(variables.values()))
            raise RuntimeError(f"{names}: {error['msg']}") from None
        if not 1 <= self.agent_access_minutes <= 60:
            raise RuntimeError("ROTA_AGENT_ACCESS_MINUTES must be from 1 to 60")
        if require_authentication and self.identity_users_file and not (Path(self.identity_users_file).is_absolute() and Path(self.identity_users_file).is_file()):
            raise RuntimeError("ROTA_IDENTITY_USERS_FILE must name an existing users file by its absolute path")
        if not valid_http_url(self.public_origin, origin_only=True):
            raise RuntimeError("PUBLIC_ORIGIN must be a single HTTP(S) origin without a path")
        origin = urlparse(self.public_origin)
        if self.environment == "production":
            if not self.database_url.startswith("postgresql+psycopg://"):
                raise RuntimeError("Production requires PostgreSQL with the psycopg driver")
            if origin.scheme != "https":
                raise RuntimeError("Production requires an HTTPS origin")
            if not require_authentication:  # The worker serves no sign-in endpoints or users file.
                return
            if require_proxy:
                try:
                    peer = IPv4Address(self.forwarded_allow_ips)
                    if str(peer) != self.forwarded_allow_ips or peer.is_unspecified or peer.is_multicast:
                        raise ValueError()
                except ValueError:
                    raise RuntimeError("FORWARDED_ALLOW_IPS must contain the edge container's exact IPv4 address in production") from None
            if self.identity_users_file and self.oidc_issuer and self.oidc_issuer != self.public_origin + "/authelia":
                raise RuntimeError("ROTA_IDENTITY_USERS_FILE cannot be combined with an external OIDC issuer in production")
            if not self.identity_users_file:
                raise RuntimeError("Production requires a managed identity store for Rota passwords and break-glass access")
        if (require_authentication and self.environment == "production" and password_login_enabled(self)
                and self.password_login_progressive_delay and not self.fmuc_data_key):
            raise RuntimeError("FMUC_DATA_KEY is required for progressive password sign-in")
        if require_authentication and self.environment == "production" and not self.fmuc_data_key:
            # Sign-in event and rate-limit keys are keyed hashes; a keyless production cannot store them safely.
            raise RuntimeError("FMUC_DATA_KEY is required for sign-in in production")
        if require_authentication:
            _ = self.common_password_hashes
