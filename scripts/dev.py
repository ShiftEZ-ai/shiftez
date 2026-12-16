#!/usr/bin/env python3
"""Foreground development API + worker supervisor. Never seeds or migrates data."""
import argparse
from contextlib import contextmanager
import getpass
import hmac
import os
from pathlib import Path
import signal
import secrets
import subprocess
import sys
import time
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from apps.api.settings import Settings, env_alias_names, secret_from_env_alias
from apps.api.data_crypto import data_key_from_secret
from scripts.system_command import LEGACY_PREFIX

BIND_HOST = '127.0.0.1'


def api_origin(port):
    return f'http://{BIND_HOST}:{port}'


def stop_processes(processes):
    for child in processes:
        if child.poll() is None:
            child.terminate()


@contextmanager
def development_processes(port, env, **options):
    commands = (
        [sys.executable, '-m', 'uvicorn', 'apps.api.main:app', '--host', BIND_HOST, '--port', str(port), '--no-access-log'],
        [sys.executable, '-m', 'apps.worker.main'],
    )
    processes = []
    try:
        for command in commands:
            processes.append(subprocess.Popen(command, cwd=ROOT, env=env, **options))
        yield processes
    finally:
        stop_processes(processes)
        for child in processes:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def _read_development_key(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 128:
        raise RuntimeError("Invalid development ROTA_DATA_KEY file; restore it before starting")
    value = path.read_text(encoding="ascii").removesuffix("\n").removesuffix("\r")
    if not data_key_from_secret(value):
        raise RuntimeError("Empty development ROTA_DATA_KEY file; restore it before starting")
    return value


def configure_development_key():
    if os.environ.get("ROTA_ENV") != "development":
        return
    neutral, legacy = env_alias_names("DATA_KEY")
    if not any(name in os.environ for name in (neutral, neutral + "_FILE", legacy, legacy + "_FILE")):
        directory = ROOT / ".run" / "development"
        neutral_path = directory / "rota_data_key"
        legacy_path = directory / f"{LEGACY_PREFIX}_data_key"
        has_neutral = neutral_path.exists() or neutral_path.is_symlink()
        has_legacy = legacy_path.exists() or legacy_path.is_symlink()
        if has_neutral and has_legacy:
            neutral_value = _read_development_key(neutral_path)
            legacy_value = _read_development_key(legacy_path)
            if not hmac.compare_digest(neutral_value.encode("utf-8"), legacy_value.encode("utf-8")):
                raise RuntimeError("Conflicting development ROTA_DATA_KEY files; keep one before starting")
            value = neutral_value
        elif has_legacy:
            value = _read_development_key(legacy_path)
        else:
            if not has_neutral:
                neutral_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    descriptor = os.open(neutral_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    pass
                else:
                    try:
                        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
                            if os.name == "nt":
                                subprocess.run(["icacls", str(neutral_path), "/inheritance:r", "/grant:r",
                                                f"{getpass.getuser()}:F"], check=True, capture_output=True)
                            stream.write(secrets.token_hex(32))
                    except BaseException:
                        neutral_path.unlink()
                        raise
            value = _read_development_key(neutral_path)
        # Children inherit the value; the local file also works on Windows without Linux secret-file flags.
        os.environ[neutral] = value
    data_key_from_secret(secret_from_env_alias("DATA_KEY", optional=True))  # Validates; raises on malformed keys.


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port',type=int,default=8000)
    args=parser.parse_args()
    if not 1024<=args.port<=65535:parser.error('Use an unprivileged port between 1024 and 65535')
    os.environ.setdefault('ROTA_ENV','development')  # this supervisor is development-only; an unset ROTA_ENV elsewhere means production
    configure_development_key()
    settings=Settings.from_env()
    if settings.environment=='production':parser.error('Use the reviewed deployment process, not the development supervisor, for production')
    if not (ROOT/'apps/web/dist/index.html').exists():parser.error('Run python scripts/build_web.py first')
    env={**os.environ,'ROTA_ENV':settings.environment,'DATABASE_URL':settings.database_url,'PUBLIC_ORIGIN':os.environ.get('PUBLIC_ORIGIN') or api_origin(args.port)}
    # SQLite live notifications are process-local; PostgreSQL fans out through LISTEN/NOTIFY.
    env.setdefault('WEB_CONCURRENCY', '2' if settings.database_url.startswith('postgresql') else '1')
    try:
        with development_processes(args.port,env) as processes:
            signal.signal(signal.SIGTERM,lambda *_:stop_processes(processes))
            print(f'Development only: {api_origin(args.port)} — API and worker run in this foreground process.',flush=True)
            while all(p.poll() is None for p in processes):time.sleep(.25)
            raise SystemExit(next((p.returncode for p in processes if p.poll() is not None),1))
    except KeyboardInterrupt:pass
if __name__=='__main__':main()
