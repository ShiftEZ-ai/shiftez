from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class RuffConfigTests(unittest.TestCase):
    def test_repo_passes_and_real_violation_is_rejected(self) -> None:
        root = Path(__file__).resolve().parents[1]
        clean = subprocess.run(
            [sys.executable, "-m", "ruff", "check", "."],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)

        with tempfile.TemporaryDirectory() as temporary_directory:
            violation = Path(temporary_directory) / "violation.py"
            violation.write_text(
                "def broken(value=[]):\n    return missing_name\n"
            )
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

        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("F821", rejected.stdout + rejected.stderr)
        self.assertIn("B006", rejected.stdout + rejected.stderr)


if __name__ == "__main__":
    unittest.main()
