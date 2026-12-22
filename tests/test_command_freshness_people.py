"""Commands about people, sign-ins, roles, skills and the catalogue: after each one no remembered answer is out of date (see command_freshness.py)."""
import pytest

from .api_refusal_sweep import prepared  # noqa: F401
from .command_freshness import check_command, parameters, worlds  # noqa: F401


@pytest.mark.parametrize('worlds, name', parameters('people'), indirect=['worlds'])
def test_remembered_answers_are_current_after_the_command(prepared, name):  # noqa: F811
    check_command(prepared, name)
