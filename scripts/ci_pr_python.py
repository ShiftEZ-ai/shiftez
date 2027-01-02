"""Optionally use one verified python-build-standalone archive for CI shards."""

import hashlib
import os
from pathlib import Path
import sqlite3
import ssl
import subprocess
import sys
import tempfile

VERSION = "3.13.18"
RELEASE = "20261211"
SHA256 = "611aa9224aa2888f72cb561e68938a16fd6fdfef92a2bbdaee439adf54b61dca"
URL = (f"https://github.com/astral-sh/python-build-standalone/releases/download/{RELEASE}/"
       f"cpython-{VERSION}%2B{RELEASE}-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz")


def verify(archive):
    with archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != SHA256:
            raise ValueError("standalone Python archive checksum mismatch")


def prepare(archive):
    """Only main downloads the release. Publish the archive, never an installed environment."""
    subprocess.run(["curl", "--fail", "--silent", "--show-error", "--location", "--proto", "=https",
                    "--retry", "2", "--retry-delay", "2", "--retry-connrefused",
                    "--connect-timeout", "15", "--max-time", "30", "--output", archive, URL], check=True, timeout=100)
    verify(archive)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print("verified=true", file=output)


def activate(archive):
    """Leave setup-python first on PATH until all checks, including the interpreter probe, pass."""
    verify(archive)
    # The score-check worker starts this interpreter under a different UID. RUNNER_TEMP can be under a private home.
    dest = Path(tempfile.mkdtemp(prefix="pr-python-", dir="/tmp"))
    subprocess.run(["tar", "-xzf", archive, "-C", dest], check=True, timeout=30)
    dest.chmod(0o755)
    bin_dir = dest / "python/bin"
    probe = subprocess.run(
        [bin_dir / "python", "-I", "-c",
         "import pip, sqlite3, ssl, sys; print(sys.version.split()[0], sqlite3.sqlite_version, ssl.OPENSSL_VERSION)"],
        capture_output=True, text=True, check=True, timeout=10,
    )
    version, sqlite, openssl = probe.stdout.strip().split(maxsplit=2)
    if version != VERSION:
        raise ValueError("standalone Python version mismatch")
    launcher = ["sudo", "-n"] if os.geteuid() else []
    subprocess.run(
        [*launcher, "setpriv", "--reuid=nobody", "--regid=nogroup", "--clear-groups", "--",
         bin_dir / "python", "-I", "-B", "-c", "import encodings, sqlite3, ssl"],
        cwd="/tmp", env={}, capture_output=True, check=True, timeout=10,
    )
    with Path(os.environ["GITHUB_PATH"]).open("a", encoding="utf-8") as path:
        print(bin_dir, file=path)
    print(f"Using python-build-standalone {version}+{RELEASE}, SQLite {sqlite}, {openssl}")


def main():
    archive = Path(os.environ["RUNNER_TEMP"]) / "pr-python.tar.gz"
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    ref = os.environ.get("GITHUB_REF", "")
    seed = os.environ.get("CI_PR_PYTHON_SEED") == "true"
    try:
        is_main_push = event == "push" and ref == "refs/heads/main"
        if event in ("pull_request", "merge_group") or is_main_push:
            if sys.version.split()[0] != VERSION:
                raise ValueError("setup-python version differs from the pinned version")
            if is_main_push and seed and not archive.exists():
                prepare(archive)
            activate(archive)
            return
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"::warning::Optional standalone interpreter unavailable ({type(error).__name__})")
    print(f"Using setup-python {sys.version.split()[0]}, SQLite {sqlite3.sqlite_version}, {ssl.OPENSSL_VERSION}")


if __name__ == "__main__":
    main()
