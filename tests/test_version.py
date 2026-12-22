import json
from pathlib import Path
import re

from setuptools.config.pyprojecttoml import read_configuration

from apps.api.version import __version__

import pytest

pytestmark = pytest.mark.invariant


ROOT = Path(__file__).resolve().parents[1]


def test_release_version_agrees_across_api_web_and_package():
    assert re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", __version__)
    generated = (ROOT / "apps/web/src/generated.ts").read_text(encoding="utf-8")
    assert f"export const APP_VERSION = {json.dumps(__version__)};" in generated.splitlines()
    assert read_configuration(ROOT / "pyproject.toml")["project"]["version"] == __version__
