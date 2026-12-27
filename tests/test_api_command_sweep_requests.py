"""Commands about leave, requests, swaps, wishes, events and messages: each valid request is refused for everyone else, then accepted (see api_command_sweep.py)."""
import pytest

from .api_command_sweep import cases, check_command
from .api_command_sweep_pool import command_prepared, command_worlds  # noqa: F401


@pytest.mark.parametrize('name', cases('requests'))
def test_valid_command_is_refused_for_everyone_else_then_accepted(command_prepared, name):  # noqa: F811
    check_command(command_prepared, name)
