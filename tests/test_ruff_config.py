from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from scripts.check_changed_python_lint import (
    filter_added_line_findings,
    parse_added_lines,
)


def _run_changed_line_gate(
    temporary_directory: Path, relative_path: str, source: str
) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[1]
    (temporary_directory / "scripts").mkdir()
    (temporary_directory / "pyproject.toml").write_text(
        (root / "pyproject.toml").read_text()
    )
    (temporary_directory / "scripts/check_changed_python_lint.py").write_text(
        (root / "scripts/check_changed_python_lint.py").read_text()
    )
    subprocess.run(["git", "init", "--quiet"], cwd=temporary_directory, check=True)
    subprocess.run(
        ["git", "config", "user.email", "ruff-tests@example.invalid"],
        cwd=temporary_directory,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Ruff tests"],
        cwd=temporary_directory,
        check=True,
    )
    (temporary_directory / ".keep").write_text("synthetic\n")
    subprocess.run(["git", "add", "."], cwd=temporary_directory, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "baseline"],
        cwd=temporary_directory,
        check=True,
    )
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=temporary_directory, text=True
    ).strip()
    target = temporary_directory / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source)
    subprocess.run(["git", "add", "."], cwd=temporary_directory, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "candidate"],
        cwd=temporary_directory,
        check=True,
    )
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=temporary_directory, text=True
    ).strip()
    return subprocess.run(
        [sys.executable, "scripts/check_changed_python_lint.py"],
        cwd=temporary_directory,
        env={"BASE_SHA": base, "HEAD_SHA": head, **os.environ},
        check=False,
        capture_output=True,
        text=True,
    )


def test_changed_line_gate_allows_style_and_synthetic_test_patterns() -> None:
    source = (
        "from random import choice\n\n"
        "def test_synthetic_fixture() -> None:\n"
        "    fake_test_password = 'synthetic-password'\n"
        "    very_long_value = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'\n"
        "    assert choice([True, False])\n"
        "    assert very_long_value\n"
    )
    with tempfile.TemporaryDirectory() as directory:
        result = _run_changed_line_gate(Path(directory), "tests/candidate.py", source)

    assert result.returncode == 0, result.stdout + result.stderr


def test_changed_line_gate_rejects_production_mutable_defaults_and_shell() -> None:
    source = (
        "import subprocess\n\n"
        "def run_command(command: list[str] = []) -> None:\n"
        "    subprocess.run(command, shell=True)\n"
    )
    with tempfile.TemporaryDirectory() as directory:
        result = _run_changed_line_gate(Path(directory), "apps/api/candidate.py", source)

    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "B006" in output
    assert "S602" in output


def test_changed_line_filter_matches_absolute_ruff_paths() -> None:
    diff = """\
diff --git a/apps/api/example.py b/apps/api/example.py
--- a/apps/api/example.py
+++ b/apps/api/example.py
@@ -1,1 +1,2 @@
"""
    added_lines = parse_added_lines(diff)
    root = Path(__file__).resolve().parents[1]
    findings = [
        {"filename": str(root / "apps/api/example.py"), "location": {"row": 1}},
        {"filename": str(root / "apps/api/example.py"), "location": {"row": 9}},
    ]

    assert filter_added_line_findings(findings, added_lines, root) == findings[:1]


def test_repo_passes_and_real_violation_is_rejected() -> None:
    root = Path(__file__).resolve().parents[1]
    clean = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "."],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    assert clean.returncode == 0, clean.stdout + clean.stderr

    with tempfile.TemporaryDirectory() as temporary_directory:
        violation = Path(temporary_directory) / "violation.py"
        violation.write_text("def broken(value=[]):\n    return missing_name\n")
        rejected = subprocess.run(
            [
                sys.executable,
                "-m",
                "ruff",
                "check",
                "--config",
                str(root / "pyproject.toml"),
                str(violation),
            ],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )

    assert rejected.returncode != 0
    assert "F821" in rejected.stdout + rejected.stderr
    assert "B006" in rejected.stdout + rejected.stderr
