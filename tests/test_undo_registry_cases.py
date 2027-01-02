"""Every entry of the client's Undo registry has a case in undo_cases.py. test_undo_registry.py runs the cases, which takes
minutes; this check is fast enough for every pull request that changes the registry."""
import pytest

from .undo_cases import CASES
from .undo_client import undo_registry

pytestmark = [pytest.mark.integration, pytest.mark.invariant(guards=("apps/web/src/api.ts", "tests/undo_cases.py", "tests/undo_client.py"))]


def test_every_registry_entry_has_a_case(client_modules):
    assert undo_registry(client_modules) == set(CASES)
