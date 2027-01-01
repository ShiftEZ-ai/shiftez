"""Stage 1 server-side neutral/legacy env alias reading, conflict/mixed-source rejection and rollback parity."""
import base64
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import uuid

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import httpx
import jwt
import pytest

from apps.api import auth, data_crypto, models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import (access, auth_configuration, feedback, github_integrations, leadership, mailboxes, pwa,
                               pwa_transport, score_check_provider)
from apps.api.settings import (MAX_SECRET_BYTES, Settings, env_alias_names, secret_from_env_alias)
from apps.worker import email_delivery as email, main as worker
from packages.domain.rule_lines import scoring_default_id
from scripts import dev, golden_scenarios, preflight
from scripts.system_command import LEGACY_PREFIX, MAINTENANCE_ISSUER

SECRET_SUFFIXES = (
    "DATA_KEY",
    "VAPID_PRIVATE_KEY",
    "VAPID_DRAINING_KEYS",
    "M365_CLIENT_SECRET",
    "SMTP_PASSWORD",
)
STRING_SUFFIXES = (
    ("VAPID_KEY_ID", "vapid_key_id", "", True, "synthetic-key-1", "synthetic-key-2"),
    ("VAPID_SUBJECT", "vapid_subject", "", True, "mailto:push@example.test", "mailto:other@example.test"),
    ("SMTP_PRIVATE_HOST_ALLOWLIST", "smtp_private_host_allowlist", "", False, "relay.example.test", "other.example.test"),
    ("SMTP_SENDER_ALLOWLIST", "smtp_sender_allowlist", "", False, "@example.test", "@other.example.test"),
    ("STATUS_DIRECTORY", "status_directory", "/data/status", False, "/tmp/status-a", "/tmp/status-b"),
)
INT_SUFFIXES = (
    ("WORKER_HEARTBEAT_MAX_AGE_SECONDS", "worker_heartbeat_max_age_seconds", 180, 240, 300, 1, 86400),
    ("WORKER_EMAIL_MAX_PER_PASS", "worker_email_max_per_pass", 10, 25, 40, 1, 10000),
    ("WORKER_EMAIL_BUDGET_SECONDS", "worker_email_budget_seconds", 5, 12, 20, 1, 60),
    ("MONITOR_EVENTS_PER_MINUTE", "monitor_events_per_minute", 60, 90, 120, 1, 10000),
    ("PUBLIC_STATUS_INTAKE_PER_HOUR", "public_status_intake_per_hour", 5, 10, 20, 1, 1000),
)
ALL_TRANSITION_SUFFIXES = (
    *SECRET_SUFFIXES,
    *(row[0] for row in STRING_SUFFIXES),
    *(row[0] for row in INT_SUFFIXES),
    "SMTP_HOST",
    "SMTP_PORT",
    "PUBLISH_TEST_PEOPLE_ONLY",
    "HEARTBEAT_APP_URL",
)
SYNTHETIC_KEY = bytes(range(32)).hex()
SYNTHETIC_OTHER_KEY = bytes(reversed(range(32))).hex()
DATA_KEY_ATTR = f"{LEGACY_PREFIX}_data_key"


def clear_alias_env(monkeypatch):
    for suffix in ALL_TRANSITION_SUFFIXES:
        for name in env_alias_names(suffix):
            monkeypatch.delenv(name, raising=False)
            monkeypatch.delenv(name + "_FILE", raising=False)
    for extra in (
        "ROTA_ENV", "ROTA_DEPLOYMENT", "DATABASE_URL", "DATABASE_URL_FILE", "PUBLIC_ORIGIN",
        "ROTA_IDENTITY_USERS_FILE", "FORWARDED_ALLOW_IPS", "ROTA_PASSWORD_LOGIN_ENABLED",
        "ROTA_PASSWORD_LOGIN_PROGRESSIVE_DELAY", "ROTA_ALLOW_DISPOSABLE_TEST_DB", "ROTA_ALLOW_TEST_ROLES",
        "OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET", "OIDC_CLIENT_SECRET_FILE",
        "OIDC_REDIRECT_URI", "OIDC_ALLOWED_HOSTS",
    ):
        monkeypatch.delenv(extra, raising=False)


def write_secret_file(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def vapid_b64() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    raw = key.private_numbers().private_value.to_bytes(32, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def set_production_base_env(monkeypatch, users_file: Path, common_passwords: Path, *, deployment: str | None = None):
    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "production")
    if deployment is not None:
        monkeypatch.setenv("ROTA_DEPLOYMENT", deployment)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://runtime:synthetic@db.invalid/rota")
    monkeypatch.setenv("PUBLIC_ORIGIN", "https://rota.invalid")
    monkeypatch.setenv("ROTA_IDENTITY_USERS_FILE", str(users_file))
    monkeypatch.setenv("ROTA_COMMON_PASSWORDS_FILE", str(common_passwords))
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "192.0.2.18")


@pytest.mark.parametrize("mode", ["missing", "legacy", "neutral", "matching-dual", "legacy-file", "neutral-file", "matching-dual-files"])
def test_secret_aliases_support_legacy_neutral_matching_and_files(monkeypatch, tmp_path, mode):
    for suffix in SECRET_SUFFIXES:
        clear_alias_env(monkeypatch)
        monkeypatch.setenv("ROTA_ENV", "production")
        neutral, legacy = env_alias_names(suffix)
        value = SYNTHETIC_KEY if suffix == "DATA_KEY" else f"synthetic-{suffix.lower()}-value"
        file_a = write_secret_file(tmp_path / f"{suffix}-a", value + "\n")
        file_b = write_secret_file(tmp_path / f"{suffix}-b", value + "\r\n")

        if mode == "legacy":
            monkeypatch.setenv(legacy, value)
        elif mode == "neutral":
            monkeypatch.setenv(neutral, value)
        elif mode == "matching-dual":
            monkeypatch.setenv(legacy, value)
            monkeypatch.setenv(neutral, value)
        elif mode == "legacy-file":
            monkeypatch.setenv(legacy + "_FILE", str(file_a))
        elif mode == "neutral-file":
            monkeypatch.setenv(neutral + "_FILE", str(file_a))
        elif mode == "matching-dual-files":
            monkeypatch.setenv(legacy + "_FILE", str(file_a))
            monkeypatch.setenv(neutral + "_FILE", str(file_b))

        expected = "" if mode == "missing" else value
        assert secret_from_env_alias(suffix, optional=True) == expected
        assert secret_from_env_alias(suffix, optional=False) == expected


@pytest.mark.parametrize("pair", [
    "neutral+neutral_file",
    "legacy+legacy_file",
    "neutral+legacy_file",
    "legacy+neutral_file",
    "direct-conflict",
    "direct-empty-vs-set",
    "file-conflict",
    "file-present-vs-missing",
])
def test_secret_aliases_reject_conflicting_and_mixed_sources_without_leaking(monkeypatch, tmp_path, pair):
    first = "synthetic-first-secret-value"
    second = "synthetic-second-secret-value"
    file_a = write_secret_file(tmp_path / "a", first)
    file_b = write_secret_file(tmp_path / "b", second)
    missing = tmp_path / "absent"
    for suffix in SECRET_SUFFIXES:
        clear_alias_env(monkeypatch)
        monkeypatch.setenv("ROTA_ENV", "test")
        neutral, legacy = env_alias_names(suffix)

        if pair == "neutral+neutral_file":
            monkeypatch.setenv(neutral, first)
            monkeypatch.setenv(neutral + "_FILE", str(file_a))
        elif pair == "legacy+legacy_file":
            monkeypatch.setenv(legacy, first)
            monkeypatch.setenv(legacy + "_FILE", str(file_a))
        elif pair == "neutral+legacy_file":
            monkeypatch.setenv(neutral, first)
            monkeypatch.setenv(legacy + "_FILE", str(file_a))
        elif pair == "legacy+neutral_file":
            monkeypatch.setenv(legacy, first)
            monkeypatch.setenv(neutral + "_FILE", str(file_a))
        elif pair == "direct-conflict":
            monkeypatch.setenv(neutral, first)
            monkeypatch.setenv(legacy, second)
        elif pair == "direct-empty-vs-set":
            monkeypatch.setenv(neutral, "")
            monkeypatch.setenv(legacy, first)
        elif pair == "file-conflict":
            monkeypatch.setenv(neutral + "_FILE", str(file_a))
            monkeypatch.setenv(legacy + "_FILE", str(file_b))
        elif pair == "file-present-vs-missing":
            monkeypatch.setenv(neutral + "_FILE", str(file_a))
            monkeypatch.setenv(legacy + "_FILE", str(missing))

        with pytest.raises(RuntimeError) as error:
            secret_from_env_alias(suffix, optional=True)
        text = str(error.value)
        assert first not in text and second not in text and str(tmp_path) not in text
        assert LEGACY_PREFIX.lower() not in text.lower()
        if "+" in pair:
            assert "never both" in text
        else:
            assert "Conflicting values" in text
        with pytest.raises(RuntimeError):
            Settings.from_env()


@pytest.mark.parametrize("kind", ["world_readable", "symlink", "fifo", "directory", "relative", "multiline", "nul", "oversized", "invalid_utf8"])
def test_secret_file_protections_hold_for_neutral_legacy_and_dual_mounts(monkeypatch, tmp_path, kind):
    good = write_secret_file(tmp_path / "good", "synthetic-protected-value", 0o600)
    bad = tmp_path / "bad"
    if kind == "world_readable":
        write_secret_file(bad, "synthetic-protected-value", 0o644)
    elif kind == "symlink":
        bad.symlink_to(good)
    elif kind == "fifo":
        os.mkfifo(bad, 0o600)
    elif kind == "directory":
        bad.mkdir()
    elif kind == "relative":
        bad = Path("relative-secret")
    elif kind == "multiline":
        write_secret_file(bad, "line1\nline2", 0o600)
    elif kind == "nul":
        write_secret_file(bad, "a\x00b", 0o600)
    elif kind == "oversized":
        write_secret_file(bad, "x" * (MAX_SECRET_BYTES + 1), 0o600)
    elif kind == "invalid_utf8":
        bad.write_bytes(b"\xff\xfe")
        bad.chmod(0o600)

    for suffix in SECRET_SUFFIXES:
        neutral, legacy = env_alias_names(suffix)
        for which in ("neutral", "legacy", "dual-bad-legacy"):
            clear_alias_env(monkeypatch)
            monkeypatch.setenv("ROTA_ENV", "production")
            if which == "neutral":
                monkeypatch.setenv(neutral + "_FILE", str(bad))
            elif which == "legacy":
                monkeypatch.setenv(legacy + "_FILE", str(bad))
            else:
                monkeypatch.setenv(neutral + "_FILE", str(good))
                monkeypatch.setenv(legacy + "_FILE", str(bad))

            with pytest.raises(RuntimeError) as error:
                secret_from_env_alias(suffix, optional=True)
            assert "synthetic-protected-value" not in str(error.value) and str(tmp_path) not in str(error.value)


@pytest.mark.parametrize("suffix,attr,default,strips,first,second", STRING_SUFFIXES)
def test_string_env_aliases_support_defaults_neutral_legacy_matching_and_reject_conflicts(
    monkeypatch, suffix, attr, default, strips, first, second
):
    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "test")
    neutral, legacy = env_alias_names(suffix)
    assert getattr(Settings.from_env(), attr) == default

    monkeypatch.setenv(legacy, f" {first} " if strips else first)
    assert getattr(Settings.from_env(), attr) == first

    monkeypatch.delenv(legacy)
    monkeypatch.setenv(neutral, f" {first} " if strips else first)
    assert getattr(Settings.from_env(), attr) == first

    monkeypatch.setenv(legacy, first)
    assert getattr(Settings.from_env(), attr) == first

    monkeypatch.setenv(legacy, second)
    with pytest.raises(RuntimeError, match=f"Conflicting values for {neutral}") as error:
        Settings.from_env()
    assert first not in str(error.value) and second not in str(error.value)


@pytest.mark.parametrize("suffix,attr,default,first,second,minimum,maximum", INT_SUFFIXES)
def test_integer_env_aliases_preserve_defaults_and_reject_conflicts_malformed_and_bounds(
    monkeypatch, suffix, attr, default, first, second, minimum, maximum
):
    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "test")
    neutral, legacy = env_alias_names(suffix)
    assert getattr(Settings.from_env(), attr) == default

    monkeypatch.setenv(legacy, str(first))
    settings = Settings.from_env()
    assert getattr(settings, attr) == first
    settings.check()

    monkeypatch.delenv(legacy)
    monkeypatch.setenv(neutral, str(first))
    settings = Settings.from_env()
    assert getattr(settings, attr) == first
    settings.check()

    monkeypatch.setenv(legacy, str(first))
    assert getattr(Settings.from_env(), attr) == first

    monkeypatch.setenv(legacy, str(second))
    with pytest.raises(RuntimeError, match=f"Conflicting values for {neutral}"):
        Settings.from_env()

    monkeypatch.delenv(legacy)
    for malformed in ("", "bad", "1.5", "1_0", f" {first} ", "\u0661\u0660"):
        monkeypatch.setenv(neutral, malformed)
        with pytest.raises(ValueError, match=f"{neutral} must be an integer") as error:
            Settings.from_env()
        assert malformed not in str(error.value) or malformed == ""

    monkeypatch.setenv(neutral, str(first))
    monkeypatch.setenv(legacy, "bad")
    with pytest.raises(ValueError, match=f"{neutral} must be an integer"):
        Settings.from_env()

    monkeypatch.delenv(legacy)
    for out_of_bounds in (minimum - 1, maximum + 1):
        monkeypatch.setenv(neutral, str(out_of_bounds))
        with pytest.raises(RuntimeError):
            Settings.from_env().check()


def test_publish_test_people_only_aliases_production_guard_and_malformed_values(monkeypatch, tmp_path, common_passwords_file):
    users = tmp_path / "users.json"
    users.write_text('{"users": {}}', encoding="utf-8")
    neutral, legacy = env_alias_names("PUBLISH_TEST_PEOPLE_ONLY")
    neutral_key, _ = env_alias_names("DATA_KEY")

    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "test")
    assert Settings.from_env().publish_test_people_only is False

    for env_name in (legacy, neutral):
        clear_alias_env(monkeypatch)
        monkeypatch.setenv("ROTA_ENV", "test")
        monkeypatch.setenv(env_name, "true")
        assert Settings.from_env().publish_test_people_only is True
        monkeypatch.setenv(env_name, "false")
        assert Settings.from_env().publish_test_people_only is False

    # Matching dual aliases agree, conflicting aliases fail closed.
    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "test")
    monkeypatch.setenv(neutral, "true")
    monkeypatch.setenv(legacy, "true")
    assert Settings.from_env().publish_test_people_only is True
    monkeypatch.setenv(legacy, "false")
    with pytest.raises(RuntimeError, match=f"Conflicting values for {neutral}"):
        Settings.from_env()

    # Malformed boolean values fail closed on either alias.
    for bad in ("", "1", "0", "yes", "TRUE", "False", " true "):
        clear_alias_env(monkeypatch)
        monkeypatch.setenv("ROTA_ENV", "test")
        monkeypatch.setenv(neutral, bad)
        with pytest.raises(RuntimeError, match=f"{neutral} must be 'true' or 'false'"):
            Settings.from_env()

    # Production refuses either neutral, legacy, or matching-dual true (for both API and worker).
    for names in ((neutral,), (legacy,), (neutral, legacy)):
        set_production_base_env(monkeypatch, users, common_passwords_file)
        monkeypatch.setenv(neutral_key, SYNTHETIC_KEY)
        for name in names:
            monkeypatch.setenv(name, "true")
        settings = Settings.from_env()
        for worker_mode in (False, True):
            with pytest.raises(RuntimeError, match="must be absent in production"):
                settings.check(require_authentication=not worker_mode)
            report = preflight.inspect(settings, require_production=True, worker=worker_mode)
            assert not report["passed"]

    # DEV (ROTA_ENV=production + ROTA_DEPLOYMENT=dev) permits neutral true.
    set_production_base_env(monkeypatch, users, common_passwords_file, deployment="dev")
    monkeypatch.setenv(neutral_key, SYNTHETIC_KEY)
    monkeypatch.setenv(neutral, "true")
    Settings.from_env().check(require_proxy=True)


def test_preflight_api_and_worker_checks_accept_neutral_and_reject_conflicts_without_leaking(
        monkeypatch, tmp_path, capsys, common_passwords_file):
    users = tmp_path / "users.json"
    users.write_text('{"users": {}}', encoding="utf-8")
    neutral_key, legacy_key = env_alias_names("DATA_KEY")
    neutral_status, _ = env_alias_names("STATUS_DIRECTORY")
    neutral_hb, _ = env_alias_names("WORKER_HEARTBEAT_MAX_AGE_SECONDS")
    key_file = write_secret_file(tmp_path / "data-key", SYNTHETIC_KEY + "\n", 0o600)

    # Neutral direct and neutral _FILE both pass production API preflight.
    for setup in ("neutral", "neutral-file", "matching-dual"):
        set_production_base_env(monkeypatch, users, common_passwords_file)
        if setup == "neutral":
            monkeypatch.setenv(neutral_key, SYNTHETIC_KEY)
        elif setup == "neutral-file":
            monkeypatch.setenv(neutral_key + "_FILE", str(key_file))
        else:
            monkeypatch.setenv(neutral_key, SYNTHETIC_KEY)
            monkeypatch.setenv(legacy_key, SYNTHETIC_KEY)
        monkeypatch.setenv(neutral_status, str(tmp_path))
        monkeypatch.setenv(neutral_hb, "240")
        result = preflight.inspect(Settings.from_env(), require_production=True)
        assert next(c for c in result["checks"] if c["check"] == "configuration")["status"] == "passed"
        assert SYNTHETIC_KEY not in json.dumps(result)

    # Worker preflight passes without API key/users when neutral worker bounds are valid, and fails on invalid bounds.
    set_production_base_env(monkeypatch, users, common_passwords_file)
    monkeypatch.delenv("ROTA_IDENTITY_USERS_FILE")
    monkeypatch.setenv(neutral_hb, "300")
    monkeypatch.setenv(neutral_status, str(tmp_path))
    worker_ok = preflight.inspect(Settings.from_env(), require_production=True, worker=True)
    assert next(c for c in worker_ok["checks"] if c["check"] == "configuration")["status"] == "passed"

    monkeypatch.setenv(neutral_status, "relative-dir")
    worker_bad = preflight.inspect(Settings.from_env(), require_production=True, worker=True)
    assert next(c for c in worker_bad["checks"] if c["check"] == "configuration")["status"] == "failed"

    # CLI preflight fails closed on conflicting DATA_KEY without disclosing keys or paths.
    set_production_base_env(monkeypatch, users, common_passwords_file)
    monkeypatch.setenv(neutral_key, SYNTHETIC_KEY)
    monkeypatch.setenv(legacy_key, SYNTHETIC_OTHER_KEY)
    monkeypatch.setattr(sys, "argv", ["preflight.py", "--require-production"])
    with pytest.raises(SystemExit) as exited:
        preflight.main()
    assert exited.value.code == 1
    captured = capsys.readouterr()
    assert not json.loads(captured.out)["passed"]
    assert SYNTHETIC_KEY not in captured.out + captured.err
    assert SYNTHETIC_OTHER_KEY not in captured.out + captured.err


def test_historical_ciphertext_and_signin_buckets_stay_identical_across_stage1_and_rollback(monkeypatch, tmp_path):
    neutral_key, legacy_key = env_alias_names("DATA_KEY")
    key_file = write_secret_file(tmp_path / "data-key", SYNTHETIC_KEY, 0o600)

    def load_with(mode: str) -> Settings:
        clear_alias_env(monkeypatch)
        monkeypatch.setenv("ROTA_ENV", "test")
        if mode == "legacy":
            monkeypatch.setenv(legacy_key, SYNTHETIC_KEY)
        elif mode == "matching-dual":
            monkeypatch.setenv(legacy_key, SYNTHETIC_KEY)
            monkeypatch.setenv(neutral_key, SYNTHETIC_KEY)
        elif mode == "neutral":
            monkeypatch.setenv(neutral_key, SYNTHETIC_KEY)
        elif mode == "neutral-file":
            monkeypatch.setenv(neutral_key + "_FILE", str(key_file))
        return Settings.from_env()

    legacy_settings = load_with("legacy")
    # Historical envelopes created under legacy DATA_KEY across all persisted crypto surfaces.
    nonce = bytes(range(12))
    raw_key = bytes.fromhex(SYNTHETIC_KEY)
    github_row = SimpleNamespace(department_id="dept-1", kind="github_issues",
                                 token_ciphertext=nonce + AESGCM(raw_key).encrypt(nonce, b"synthetic-gh-token", b"dept-1github_issues"))
    oidc_envelope = data_crypto.encrypt_secret("synthetic-oidc-secret", auth_configuration.SECRET_CONTEXT, legacy_settings)
    mailbox_ctx = mailboxes._context("mailbox", "ident-1", "dept-1")
    mailbox_envelope = data_crypto.encrypt_secret("synthetic-refresh-token", mailbox_ctx, legacy_settings)
    profile = SimpleNamespace(id="prof-1", department_id="dept-1")
    profile.key_ciphertext = score_check_provider.encrypt_key(profile, "synthetic-provider-key", legacy_settings)
    baseline_buckets = auth.login_account_bucket_keys("Staff@Example.Test", legacy_settings)
    baseline_login_keys = auth.login_keys("Staff@Example.Test", "192.0.2.9", legacy_settings)

    # Forward cutover (legacy -> matching-dual -> neutral -> neutral-file) and rollback (-> legacy).
    for phase in ("matching-dual", "neutral", "neutral-file", "legacy"):
        current = load_with(phase)
        assert github_integrations.decrypt(github_row, current) == "synthetic-gh-token"
        assert data_crypto.decrypt_secret(oidc_envelope, auth_configuration.SECRET_CONTEXT, current) == "synthetic-oidc-secret"
        assert data_crypto.decrypt_secret(mailbox_envelope, mailbox_ctx, current) == "synthetic-refresh-token"
        assert score_check_provider.decrypt_key(profile, current) == "synthetic-provider-key"
        assert auth.login_account_bucket_keys("Staff@Example.Test", current) == baseline_buckets
        assert auth.login_keys("Staff@Example.Test", "192.0.2.9", current) == baseline_login_keys

    # Ciphertext written under neutral DATA_KEY also decrypts after rolling back to legacy DATA_KEY.
    neutral_settings = load_with("neutral")
    new_envelope = data_crypto.encrypt_secret("synthetic-post-cutover-secret", mailbox_ctx, neutral_settings)
    assert data_crypto.decrypt_secret(new_envelope, mailbox_ctx, legacy_settings) == "synthetic-post-cutover-secret"


def test_push_subscriptions_and_vapid_keyring_survive_neutral_cutover_and_rollback(h, monkeypatch, tmp_path):
    active_key = vapid_b64()
    draining_key = vapid_b64()
    draining_json = json.dumps({"drain-key-1": draining_key})
    key_file = write_secret_file(tmp_path / "data-key", SYNTHETIC_KEY, 0o600)
    vapid_file = write_secret_file(tmp_path / "vapid-key", active_key, 0o600)
    draining_file = write_secret_file(tmp_path / "draining-keys", draining_json, 0o600)

    def apply_env(mode: str) -> Settings:
        clear_alias_env(monkeypatch)
        monkeypatch.setenv("ROTA_ENV", "test")
        pairs = {
            "DATA_KEY": (SYNTHETIC_KEY, key_file),
            "VAPID_PRIVATE_KEY": (active_key, vapid_file),
            "VAPID_DRAINING_KEYS": (draining_json, draining_file),
        }
        for suffix, (val, path) in pairs.items():
            neutral, legacy = env_alias_names(suffix)
            if mode == "legacy":
                monkeypatch.setenv(legacy, val)
            elif mode == "neutral":
                monkeypatch.setenv(neutral, val)
            elif mode == "neutral-file":
                monkeypatch.setenv(neutral + "_FILE", str(path))
            elif mode == "matching-dual":
                monkeypatch.setenv(legacy, val)
                monkeypatch.setenv(neutral, val)
        for suffix, val in (("VAPID_KEY_ID", "active-key-1"), ("VAPID_SUBJECT", "mailto:push@example.test")):
            neutral, legacy = env_alias_names(suffix)
            if mode == "legacy":
                monkeypatch.setenv(legacy, val)
            elif mode in {"neutral", "neutral-file"}:
                monkeypatch.setenv(neutral, val)
            elif mode == "matching-dual":
                monkeypatch.setenv(legacy, val)
                monkeypatch.setenv(neutral, val)
        loaded = Settings.from_env()
        loaded.check()
        return loaded

    legacy_loaded = apply_env("legacy")
    for attr in (DATA_KEY_ATTR, "vapid_private_key", "vapid_draining_keys", "vapid_key_id", "vapid_subject"):
        object.__setattr__(h.settings, attr, getattr(legacy_loaded, attr))
    h.command("operator", "pwa.system.update", {"enabled": True, "reason": "Enable push alias test"}, revision=1)
    h.command("admin", "notification.policy.update", {"department_id": h.seed["department_id"], "push_enabled": True,
              "reason": "Enable push alias test"}, revision=1)

    from .test_pwa_push import browser_keys
    _, keys = browser_keys()
    endpoint = "https://fcm.googleapis.com/synthetic-alias-endpoint"
    sub = h.command("staff", "push.subscribe", {
        "endpoint": endpoint, "keys": keys, "installation_hint": "alias-device-1",
        "explicit_consent": True, "key_id": "active-key-1",
    })
    assert sub["subscription_id"]
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.PushSubscriptionVersion, sub["subscription_id"])
        original_digest = stored.endpoint_digest
        original_ciphertext = stored.endpoint_ciphertext

    expected_public = pwa_transport.public_key(legacy_loaded)
    expiry = int((m.now() + timedelta(hours=6)).timestamp())

    for phase in ("matching-dual", "neutral", "neutral-file", "legacy"):
        current = apply_env(phase)
        assert pwa_transport.public_key(current) == expected_public
        assert set(pwa_transport.keyring(current)) == {"active-key-1", "drain-key-1"}
        assert pwa._digest(endpoint, current) == original_digest
        assert data_crypto.decrypt_secret(original_ciphertext, pwa.context(stored, "endpoint"), current) == endpoint
        for key_id in ("active-key-1", "drain-key-1"):
            auth_header = pwa_transport.authorization(current, key_id, "https://fcm.googleapis.com", expiry)
            token, _ = auth_header.removeprefix("vapid t=").split(", k=")
            claims = jwt.decode(token, options={"verify_signature": False})
            assert claims["sub"] == "mailto:push@example.test" and claims["aud"] == "https://fcm.googleapis.com"


def test_mailbox_connect_refresh_and_reconnect_across_neutral_legacy_and_rollback(h, monkeypatch, tmp_path):
    neutral_key, legacy_key = env_alias_names("DATA_KEY")
    neutral_secret, legacy_secret = env_alias_names("M365_CLIENT_SECRET")
    client_secret = "synthetic-m365-client-secret"
    secret_file = write_secret_file(tmp_path / "m365-secret", client_secret, 0o600)

    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "test")
    monkeypatch.setenv(legacy_key, SYNTHETIC_KEY)
    monkeypatch.setenv(legacy_secret, client_secret)
    object.__setattr__(h.settings, DATA_KEY_ATTR, getattr(Settings.from_env(), DATA_KEY_ATTR))

    client = h.client("coordinator")
    with transaction(h.app.state.engine, write=True) as db:
        actor = auth.authenticate(db, client.cookies["rota_session"])
        db.get(m.Department, actor.department_id).email_settings = {
            "m365_enabled": True, "m365_tenant_id": "11111111-1111-1111-1111-111111111111",
            "m365_client_id": "22222222-2222-2222-2222-222222222222",
        }

    seen_secrets = []

    def mock_post(url, **kwargs):
        seen_secrets.append(kwargs["data"]["client_secret"])
        return httpx.Response(200, json={"access_token": "synthetic-access", "refresh_token": "synthetic-refresh-v1"},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(mailboxes.httpx, "post", mock_post)

    # Connect under legacy env vars.
    with transaction(h.app.state.engine, write=True) as db:
        query = parse_qs(urlsplit(mailboxes.start(db, actor, h.settings)["authorization_url"]).query)
        assert mailboxes.callback(db, actor, h.settings, query["state"][0], "synthetic-code") == {"connected": True}
    assert h.get("admin", "/api/email/settings")["m365_client_secret_configured"] is True

    # Cut over to neutral DATA_KEY + neutral M365_CLIENT_SECRET_FILE -> existing encrypted mailbox token works & reconnects.
    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "test")
    monkeypatch.setenv(neutral_key, SYNTHETIC_KEY)
    monkeypatch.setenv(neutral_secret + "_FILE", str(secret_file))
    object.__setattr__(h.settings, DATA_KEY_ATTR, getattr(Settings.from_env(), DATA_KEY_ATTR))
    assert h.get("admin", "/api/email/settings")["m365_client_secret_configured"] is True

    with transaction(h.app.state.engine, write=True) as db:
        assert mailboxes.access_token(db, actor.identity_id, actor.department_id, h.settings) == "synthetic-access"
        # Reconnect under neutral aliases.
        query2 = parse_qs(urlsplit(mailboxes.start(db, actor, h.settings)["authorization_url"]).query)
        assert mailboxes.callback(db, actor, h.settings, query2["state"][0], "synthetic-code-2") == {"connected": True}

    # Roll back to legacy aliases -> reconnected mailbox still decrypts and refreshes.
    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "test")
    monkeypatch.setenv(legacy_key, SYNTHETIC_KEY)
    monkeypatch.setenv(legacy_secret, client_secret)
    object.__setattr__(h.settings, DATA_KEY_ATTR, getattr(Settings.from_env(), DATA_KEY_ATTR))
    with transaction(h.app.state.engine, write=True) as db:
        assert mailboxes.access_token(db, actor.identity_id, actor.department_id, h.settings) == "synthetic-access"

    assert seen_secrets == [client_secret] * 4

    # Conflicting neutral + legacy M365_CLIENT_SECRET fails closed without leaking secret.
    monkeypatch.setenv(neutral_secret, "synthetic-conflicting-secret")
    assert h.get("admin", "/api/email/settings")["m365_client_secret_configured"] is False
    with transaction(h.app.state.engine, write=True) as db:
        with pytest.raises(Problem) as refusal:
            mailboxes.start(db, actor, h.settings)
        assert refusal.value.code == "MAILBOX_UNAVAILABLE"
        assert client_secret not in refusal.value.message and "synthetic-conflicting-secret" not in refusal.value.message


def test_smtp_aliases_handle_neutral_files_conflicts_and_malformed_ports_fail_closed(h, monkeypatch, tmp_path):
    from .test_email_delivery import configuration, dispatch, evidence, queued, source

    neutral_pw, legacy_pw = env_alias_names("SMTP_PASSWORD")
    neutral_host, legacy_host = env_alias_names("SMTP_HOST")
    neutral_port, legacy_port = env_alias_names("SMTP_PORT")
    neutral_allow, _ = env_alias_names("SMTP_PRIVATE_HOST_ALLOWLIST")
    pw = "synthetic-smtp-password"
    pw_file = write_secret_file(tmp_path / "smtp-pw", pw + "\n", 0o600)

    configuration(h, smtp_username="synthetic-sender")
    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "test")
    monkeypatch.setenv(neutral_pw + "_FILE", str(pw_file))
    monkeypatch.setenv(neutral_host, "relay.example.test")
    monkeypatch.setenv(neutral_port, "5870")
    monkeypatch.setenv(neutral_allow, "relay.example.test")
    loaded = Settings.from_env()
    object.__setattr__(h.settings, "smtp_private_host_allowlist", loaded.smtp_private_host_allowlist)
    assert h.get("admin", "/api/email/settings")["smtp_password_configured"] is True

    calls = []

    class Relay:
        def __init__(self, host, port, *, timeout, allowed_hosts):
            calls.append((host, port, allowed_hosts))
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def starttls(self, *, context):
            pass
        def login(self, username, password):
            assert username == "synthetic-sender" and password == pw
        def send_message(self, *args, **kwargs):
            return {}

    monkeypatch.setattr(email, "RestrictedSMTP", Relay)
    _, parent_id = source(h)
    queued(h, parent_id)
    dispatch(h)
    assert calls == [("relay.example.test", 5870, "relay.example.test")]
    assert evidence(h) == [("sent", None, "sent", 1)]

    # Conflicting SMTP_HOST, conflicting SMTP_PORT, malformed SMTP_PORT, and mixed SMTP_PASSWORD fail closed.
    for case in ("host-conflict", "port-conflict", "port-malformed", "password-mixed"):
        clear_alias_env(monkeypatch)
        monkeypatch.setenv("ROTA_ENV", "test")
        monkeypatch.setenv(neutral_pw, pw)
        monkeypatch.setenv(neutral_host, "relay.example.test")
        monkeypatch.setenv(neutral_port, "5870")
        if case == "host-conflict":
            monkeypatch.setenv(legacy_host, "other-relay.example.test")
        elif case == "port-conflict":
            monkeypatch.setenv(legacy_port, "2525")
        elif case == "port-malformed":
            monkeypatch.setenv(neutral_port, "not-a-port")
        elif case == "password-mixed":
            monkeypatch.setenv(legacy_pw + "_FILE", str(pw_file))
            assert h.get("admin", "/api/email/settings")["smtp_password_configured"] is False
        monkeypatch.setattr(email, "RestrictedSMTP", lambda *a, **kw: pytest.fail(f"Must fail closed on {case}"))
        _, pid = source(h)
        queued(h, pid)
        dispatch(h)
        assert evidence(h)[-1] == ("draft", "SMTP_UNCONFIGURED", "failed", 1)


def test_worker_heartbeat_url_aliases_support_neutral_legacy_matching_and_reject_conflicts(h, monkeypatch, caplog):
    neutral, legacy = env_alias_names("HEARTBEAT_APP_URL")
    url = "https://heartbeat.example.test/synthetic-check-token"
    other = "https://heartbeat.example.test/other-synthetic-token"
    requests = []
    real_client = httpx.Client

    def connect(**kwargs):
        return real_client(**kwargs, transport=httpx.MockTransport(
            lambda req: (requests.append(str(req.url)), httpx.Response(200))[1]))

    monkeypatch.setattr(worker.httpx, "Client", connect)
    monkeypatch.setattr(worker, "ALIVE_FILE", "")

    for mode in ("legacy", "neutral", "matching-dual"):
        clear_alias_env(monkeypatch)
        monkeypatch.setenv("ROTA_ENV", "test")
        monkeypatch.setattr(worker, "_beat", {})
        monkeypatch.setattr(worker, "_app_beat", {})
        requests.clear()
        if mode in {"legacy", "matching-dual"}:
            monkeypatch.setenv(legacy, url)
        if mode in {"neutral", "matching-dual"}:
            monkeypatch.setenv(neutral, url)
        worker.ping_app_heartbeat(h.app.state.engine)
        assert requests == [url]

    # Conflicting aliases fail closed without pinging or disclosing URLs.
    monkeypatch.setattr(worker, "_app_beat", {})
    requests.clear()
    monkeypatch.setenv(neutral, url)
    monkeypatch.setenv(legacy, other)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError, match=f"Conflicting values for {neutral}") as error:
            worker.ping_app_heartbeat(h.app.state.engine)
    assert requests == []
    assert "synthetic-check-token" not in str(error.value) + caplog.text
    assert "other-synthetic-token" not in str(error.value) + caplog.text


def test_dev_key_uses_neutral_default_preserves_legacy_file_and_rejects_conflicts(monkeypatch, tmp_path):
    neutral_key, legacy_key = env_alias_names("DATA_KEY")
    # Isolate direct os.environ mutations performed by configure_development_key().
    monkeypatch.setenv(neutral_key, "")
    monkeypatch.setattr(dev, "ROOT", tmp_path)
    dev_dir = tmp_path / ".run" / "development"
    neutral_file = dev_dir / "rota_data_key"
    legacy_file = dev_dir / f"{LEGACY_PREFIX}_data_key"

    # Fresh dev environment writes only the neutral default file and exports ROTA_DATA_KEY.
    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "development")
    dev.configure_development_key()
    assert neutral_file.is_file() and not legacy_file.exists()
    assert os.environ[neutral_key] == neutral_file.read_text(encoding="ascii")
    assert legacy_key not in os.environ

    # Existing legacy dev file is preserved without creating a second file.
    neutral_file.unlink()
    legacy_file.write_text(SYNTHETIC_KEY, encoding="ascii")
    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "development")
    dev.configure_development_key()
    assert os.environ[neutral_key] == SYNTHETIC_KEY
    assert not neutral_file.exists()

    # Conflicting neutral + legacy dev key files fail closed.
    neutral_file.write_text(SYNTHETIC_OTHER_KEY, encoding="ascii")
    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "development")
    with pytest.raises(RuntimeError, match="Conflicting development ROTA_DATA_KEY files"):
        dev.configure_development_key()

    # Explicit neutral env var bypasses dev files and still rejects conflicting legacy env var.
    clear_alias_env(monkeypatch)
    monkeypatch.setenv("ROTA_ENV", "development")
    monkeypatch.setenv(neutral_key, SYNTHETIC_KEY)
    dev.configure_development_key()
    monkeypatch.setenv(legacy_key, SYNTHETIC_OTHER_KEY)
    with pytest.raises(RuntimeError, match=f"Conflicting values for {neutral_key}"):
        dev.configure_development_key()


def test_stage1_preserves_persisted_issuers_contexts_ids_and_markers():
    # Historical persisted identities, encryption contexts, deterministic UUIDs and replay markers stay byte-identical.
    assert MAINTENANCE_ISSUER == f"urn:{LEGACY_PREFIX}:maintenance"
    assert access.SWAP_AUTOMATION_ISSUER == f"{LEGACY_PREFIX}:swap-automation"
    assert mailboxes._context("mailbox", "ident-1", "dept-1") == f"{LEGACY_PREFIX}:mailbox:dept-1:ident-1"
    assert mailboxes._context("oauth-verifier", "ident-1", "dept-1") == f"{LEGACY_PREFIX}:oauth-verifier:dept-1:ident-1"
    assert feedback.github_marker("rep-1") == f"<!-- {LEGACY_PREFIX}-feedback-export:rep-1 -->"
    assert scoring_default_id("dept-1", "lead-cap:t1") == str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"{LEGACY_PREFIX}:dept-1:scoring-default:lead-cap:t1")
    )
    assert leadership.ownership_id("pol-1", "type-1") == str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"{LEGACY_PREFIX}:lead-ownership:pol-1:type-1")
    )
    assert golden_scenarios.command_key({"id": "g1", "revision": 1}, "step-1") == str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"{LEGACY_PREFIX}:golden:v1:g1:1:step-1")
    )
