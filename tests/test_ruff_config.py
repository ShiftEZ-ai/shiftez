from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from scripts.check_changed_python_lint import (
    filter_added_line_findings,
    parse_added_lines,
)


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
