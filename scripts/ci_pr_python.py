"""Optionally use one verified python-build-standalone archive for pull request shards."""

import hashlib
import os
from pathlib import Path
import platform
import sqlite3
import ssl
import subprocess
import sys
import tempfile

VERSION = "3.13.18"
RELEASE = "20261211"
ARCH_SHA256 = {
    "x86_64": "611aa9224aa2888f72cb561e68938a16fd6fdfef92a2bbdaee439adf54b61dca",
    "aarch64": "6e0b9d535850b27141d953ebeec44a92e6bef5fe4e72987b14527e4942b1e6f9",
}
ARCH_ALIASES = {"amd64": "x86_64", "arm64": "aarch64"}


def target_arch(machine=None):
    raw = (platform.machine() if machine is None else machine).lower()
    arch = ARCH_ALIASES.get(raw, raw)
    if arch not in ARCH_SHA256:
        raise ValueError(f"unsupported standalone Python architecture: {raw}")
    return arch


def archive_spec(machine=None):
    arch = target_arch(machine)
    url = (f"https://github.com/astral-sh/python-build-standalone/releases/download/{RELEASE}/"
           f"cpython-{VERSION}%2B{RELEASE}-{arch}-unknown-linux-gnu-install_only_stripped.tar.gz")
    return url, ARCH_SHA256[arch]


def verify(archive, expected_sha256=None):
    if expected_sha256 is None:
        _, expected_sha256 = archive_spec()
    with archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != expected_sha256:
            raise ValueError("standalone Python archive checksum mismatch")


def prepare(archive):
    """Only main downloads the release. Publish the archive, never an installed environment."""
    url, expected_sha256 = archive_spec()
    subprocess.run(["curl", "--fail", "--silent", "--show-error", "--location", "--proto", "=https",
                    "--max-time", "45", "--output", archive, url], check=True, timeout=50)
    verify(archive, expected_sha256)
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
    try:
        if os.environ["GITHUB_EVENT_NAME"] == "pull_request":
            if sys.version.split()[0] != VERSION:
                raise ValueError("setup-python version differs from the pinned version")
            activate(archive)
            return
        if os.environ["GITHUB_REF"] == "refs/heads/main":
            prepare(archive)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"::warning::Optional PR interpreter unavailable ({type(error).__name__})")
    print(f"Using setup-python {sys.version.split()[0]}, SQLite {sqlite3.sqlite_version}, {ssl.OPENSSL_VERSION}")


if __name__ == "__main__":
    main()
