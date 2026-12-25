"""Browser files must survive pytest's browser marker selection."""
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def test_browser_files_are_selectable_by_browser_marker(tmp_path):
    # conftest.py marks by file name, so one file stands for all of them. It has no marker and asks for no browser
    # fixture: either would select it without the name.
    (tmp_path / 'conftest.py').write_text('from tests.conftest import pytest_collection_modifyitems\n')
    (tmp_path / 'test_browser_probe.py').write_text('def test_in_a_browser_file(): pass\n')
    (tmp_path / 'test_probe.py').write_text('def test_in_another_file(): pass\n')
    collected = subprocess.run([sys.executable, '-m', 'pytest', '--collect-only', '-q', str(tmp_path),
                                '-c', str(ROOT / 'pyproject.toml'), '--confcutdir', str(tmp_path),
                                '-p', 'no:cacheprovider', '-m', 'browser'], cwd=ROOT,
                               env={**os.environ, 'PYTEST_ADDOPTS': ''}, capture_output=True, text=True)
    output = collected.stdout + collected.stderr
    assert collected.returncode == 0, output
    assert '::test_in_a_browser_file' in collected.stdout, output
    assert '::test_in_another_file' not in collected.stdout, output
