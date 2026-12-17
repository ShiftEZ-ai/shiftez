import json
from pathlib import Path
import re
import subprocess
import sys

from setuptools.config.pyprojecttoml import read_configuration

from apps.api.version import __version__


ROOT = Path(__file__).resolve().parents[1]


def test_release_version_agrees_across_api_web_and_package():
    assert re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", __version__)
    generated = (ROOT / "apps/web/src/generated.ts").read_text(encoding="utf-8")
    assert f"export const APP_VERSION = {json.dumps(__version__)};" in generated.splitlines()
    assert read_configuration(ROOT / "pyproject.toml")["project"]["version"] == __version__


def test_release_tag_reads_the_target_commit(tmp_path):
    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=test", "-c", "user.email=test", "-c", "commit.gpgSign=false", *args],
            cwd=tmp_path, text=True,
        ).strip()

    git("init", "--quiet", "--template=")
    git("commit", "--quiet", "--allow-empty", "-m", "no version file")
    no_version = git("rev-parse", "HEAD")
    version_file = tmp_path / "apps/api/version.py"
    version_file.parent.mkdir(parents=True)
    version_file.write_text('__version__ = "0.0.0"\n', encoding="utf-8")
    git("add", "apps/api/version.py")
    git("commit", "--quiet", "-m", "first version")
    previous = git("rev-parse", "HEAD")
    version_file.write_text(f'__version__ = "{__version__}"\n', encoding="utf-8")
    git("commit", "--quiet", "-am", "next version")
    current = git("rev-parse", "HEAD")

    def check(tag, commit):
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/check_release_version.py"), tag, commit],
            cwd=tmp_path, capture_output=True, text=True,
        )

    assert check(f"v{__version__}", current).returncode == 0
    assert check(f"v{__version__}-rc.3", current).returncode == 0
    assert check("v0.0.0", previous).returncode == 0
    mismatch = check(f"v{__version__}-rc.3", previous)
    assert mismatch.returncode != 0 and "reports '0.0.0'" in mismatch.stderr
    invalid_tag = check(f"v{__version__}-rc", current)
    assert invalid_tag.returncode != 0 and "expected a tag" in invalid_tag.stderr
    missing_commit = check(f"v{__version__}", "missing")
    assert missing_commit.returncode != 0 and "target commit" in missing_commit.stderr
    missing_file = check(f"v{__version__}", no_version)
    assert missing_file.returncode != 0 and "single literal app version" in missing_file.stderr
    for help_flag in ("-h", "--help"):
        assert check(help_flag, current).returncode != 0
        assert check(f"v{__version__}", help_flag).returncode != 0


def test_release_tag_require_tag_enforces_immutable_annotated_tag(tmp_path):
    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=test", "-c", "user.email=test", "-c", "commit.gpgSign=false", *args],
            cwd=tmp_path, text=True,
        ).strip()

    git("init", "--quiet", "--template=")
    version_file = tmp_path / "apps/api/version.py"
    version_file.parent.mkdir(parents=True)
    version_file.write_text(f'__version__ = "{__version__}"\n', encoding="utf-8")
    git("add", "apps/api/version.py")
    git("commit", "--quiet", "-m", "first commit")
    previous = git("rev-parse", "HEAD")
    (tmp_path / "note.txt").write_text("next\n", encoding="utf-8")
    git("add", "note.txt")
    git("commit", "--quiet", "-m", "second commit")
    current = git("rev-parse", "HEAD")

    def check(*cli_args):
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/check_release_version.py"), *cli_args],
            cwd=tmp_path, capture_output=True, text=True,
        )

    untagged = f"v{__version__}-rc.4"
    assert check(untagged, current).returncode == 0
    missing = check("--require-tag", untagged, current)
    assert missing.returncode != 0 and "does not exist" in missing.stderr

    lightweight = f"v{__version__}-rc.1"
    git("tag", lightweight, current)
    light = check("--require-tag", lightweight, current)
    assert light.returncode != 0 and "must be an annotated tag" in light.stderr

    wrong_commit_tag = f"v{__version__}-rc.2"
    git("tag", "-a", "-m", "wrong target", wrong_commit_tag, previous)
    wrong = check("--require-tag", wrong_commit_tag, current)
    assert wrong.returncode != 0 and "must point directly to commit" in wrong.stderr

    annotated_rc = f"v{__version__}-rc.3"
    git("tag", "-a", "-m", "candidate", annotated_rc, current)
    assert check("--require-tag", annotated_rc, current).returncode == 0
    assert check(annotated_rc, current, "--require-tag").returncode == 0
    assert check("--require-tag", annotated_rc, "HEAD").returncode == 0

    nested_tag = f"v{__version__}-rc.5"
    git("tag", "-a", "-m", "nested", nested_tag, f"refs/tags/{annotated_rc}")
    nested = check("--require-tag", nested_tag, current)
    assert nested.returncode != 0 and "must point directly to commit" in nested.stderr

    final_tag = f"v{__version__}"
    git("tag", "-a", "-m", "release", final_tag, current)
    assert check("--require-tag", final_tag, current).returncode == 0

    abbrev = check("--req", annotated_rc, current)
    assert abbrev.returncode != 0
