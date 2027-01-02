"""The optional PR interpreter never replaces the default on a failed download or probe."""
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
import yaml

from scripts import ci_pr_python as runtime


@pytest.fixture
def runner(tmp_path, monkeypatch):
    for key, value in {
        "RUNNER_TEMP": tmp_path, "GITHUB_OUTPUT": tmp_path / "output", "GITHUB_PATH": tmp_path / "path",
        "GITHUB_REF": "refs/pull/1/merge", "GITHUB_EVENT_NAME": "pull_request",
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.setattr(runtime, "VERSION", sys.version.split()[0])
    verified = hashlib.sha256(b"verified").hexdigest()
    monkeypatch.setattr(runtime, "ARCH_SHA256", {arch: verified for arch in runtime.ARCH_SHA256})
    return tmp_path / "pr-python.tar.gz"


@pytest.mark.parametrize("contents", [None, b"", b"truncated", b"bad hash"])
def test_pr_checks_every_cache_read_before_extracting_or_running_anything(runner, contents, monkeypatch, capsys):
    if contents is not None:
        runner.write_bytes(contents)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("unverified download or program"))
    runtime.main()
    assert not (runner.parent / "path").exists() and not (runner.parent / "output").exists()
    message = capsys.readouterr().out
    assert "Using setup-python" in message and sqlite3.sqlite_version in message


@pytest.mark.parametrize("result", [
    "ok", "wrong version", "broken tar", "broken probe", "timeout", "worker denied",
])
def test_pr_activates_only_an_extracted_and_probed_interpreter(runner, result, monkeypatch, capsys):
    runner.write_bytes(b"verified")
    calls = []

    def run(args, *, check, timeout, **kwargs):
        assert check and timeout > 0
        calls.append(args)
        if args[0] == "tar":
            assert runner in args
            if result == "broken tar":
                raise subprocess.CalledProcessError(2, args)
            return
        python = calls[0][-1] / "python/bin/python"
        if len(calls) == 3:
            launcher = ["sudo", "-n"] if os.geteuid() else []
            assert args[:args.index(python)] == [*launcher, "setpriv", "--reuid=nobody", "--regid=nogroup",
                                                 "--clear-groups", "--"]
            assert kwargs["env"] == {} and kwargs["cwd"] == "/tmp"
            if result == "worker denied":
                raise subprocess.CalledProcessError(1, args)
            return
        assert args[0] == python
        if result == "broken probe":
            raise subprocess.CalledProcessError(1, args)
        if result == "timeout":
            raise subprocess.TimeoutExpired(args, timeout)
        version = "3.14.0" if result == "wrong version" else runtime.VERSION
        return subprocess.CompletedProcess(args, 0, stdout=f"{version} 3.55.0 OpenSSL test\n")

    monkeypatch.setattr(subprocess, "run", run)
    runner.parent.chmod(0o700)
    try:
        runtime.main()
        if result == "ok":
            dest = calls[0][-1]
            assert dest.parent == Path("/tmp")
            assert dest.stat().st_mode & 0o777 == 0o755
            assert runner.parent.stat().st_mode & 0o777 == 0o700
            assert len(calls) == 3
    finally:
        calls[0][-1].rmdir()
    path = runner.parent / "path"
    message = capsys.readouterr().out
    if result == "ok":
        assert path.read_text().splitlines() == [str(calls[1][0].parent)]
        assert "Using python-build-standalone" in message and "SQLite 3.55.0" in message
    else:
        assert not path.exists() and "::warning::" in message and "Using setup-python" in message
    assert not (runner.parent / "output").exists()


@pytest.mark.parametrize("result", ["ok", "corrupt", "timeout", "http failure"])
def test_only_a_verified_main_download_is_published_and_main_never_switches(runner, result, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    expected_url, _ = runtime.archive_spec()

    def download(args, *, check, timeout):
        assert check and timeout > 0 and args[0] == "curl" and args[-1] == expected_url
        runner.write_bytes(b"corrupt" if result == "corrupt" else b"verified")
        if result == "timeout":
            raise subprocess.TimeoutExpired(args, timeout)
        if result == "http failure":
            raise subprocess.CalledProcessError(22, args)

    monkeypatch.setattr(subprocess, "run", download)
    runtime.main()
    output = runner.parent / "output"
    if result == "ok":
        assert output.read_text() == "verified=true\n"
    else:
        assert not output.exists()
    assert not (runner.parent / "path").exists()


@pytest.mark.parametrize("machine,arch,expected_sha", [
    ("x86_64", "x86_64", "611aa9224aa2888f72cb561e68938a16fd6fdfef92a2bbdaee439adf54b61dca"),
    ("AMD64", "x86_64", "611aa9224aa2888f72cb561e68938a16fd6fdfef92a2bbdaee439adf54b61dca"),
    ("aarch64", "aarch64", "6e0b9d535850b27141d953ebeec44a92e6bef5fe4e72987b14527e4942b1e6f9"),
    ("arm64", "aarch64", "6e0b9d535850b27141d953ebeec44a92e6bef5fe4e72987b14527e4942b1e6f9"),
])
def test_archive_spec_selects_pinned_linux_x86_64_and_aarch64_archives(machine, arch, expected_sha):
    url, sha256 = runtime.archive_spec(machine)
    assert url == (
        f"https://github.com/astral-sh/python-build-standalone/releases/download/{runtime.RELEASE}/"
        f"cpython-{runtime.VERSION}%2B{runtime.RELEASE}-{arch}-unknown-linux-gnu-install_only_stripped.tar.gz"
    )
    assert sha256 == expected_sha


def test_unsupported_architecture_falls_back_to_setup_python(runner, monkeypatch, capsys):
    runner.write_bytes(b"verified")
    monkeypatch.setattr(runtime.platform, "machine", lambda: "riscv64")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("unsupported arch must not run subprocess"))
    runtime.main()
    assert not (runner.parent / "path").exists() and not (runner.parent / "output").exists()
    message = capsys.readouterr().out
    assert "::warning::" in message and "Using setup-python" in message


def test_patch_drift_keeps_the_runner_interpreter(runner, monkeypatch, capsys):
    monkeypatch.setattr(runtime, "VERSION", "3.13.0-other")
    monkeypatch.setattr(runtime, "activate", lambda _: pytest.fail("wrong patch"))
    runtime.main()
    assert "Using setup-python" in capsys.readouterr().out


def test_only_shards_opt_in_and_only_main_can_save_the_archive():
    workflow = yaml.safe_load((Path(__file__).parents[1] / ".github/workflows/ci.yml").read_text())
    users = {name for name, job in workflow["jobs"].items()
             if any("ci_pr_python.py" in step.get("run", "") for step in job.get("steps", []))}
    assert users == {"tests", "first", "browser"}
    for name in users:
        steps = workflow["jobs"][name]["steps"]
        restore, prepare, save = [step for step in steps if "PR interpreter" in step.get("name", "")]
        assert restore["with"] == save["with"]
        assert restore["timeout-minutes"] == 1
        log = next(step for step in steps if "sqlite3.sqlite_version" in step.get("run", ""))
        assert "github.ref == 'refs/heads/main'" in log["if"] and "steps.pr_python.outcome == 'skipped'" in log["if"]
        assert restore["continue-on-error"] and save["continue-on-error"]
        for step in (restore, prepare):
            assert step["if"].startswith("vars.CI_PR_STANDALONE_PYTHON == 'true' &&")
        assert save["if"] == "github.ref == 'refs/heads/main' && steps.pr_python.outputs.verified == 'true'"
        assert steps.index(prepare) < next(i for i, step in enumerate(steps) if "uv pip install" in step.get("run", ""))
