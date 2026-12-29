"""Commands about settings, rules, reviews and imported rotas: each valid request is refused for everyone else, then accepted (see api_command_sweep.py)."""
import pytest

from packages.contracts import schemas as s
from .api_command_sweep import FORBIDDEN, UNEXERCISED_COMMAND_KINDS, cases, check_command
from .api_command_world import LOCAL, NONMEMBER
from .api_command_sweep_pool import command_prepared, command_worlds, headers  # noqa: F401
from .api_refusal_sweep import ATTEMPT_RECORDS, changed, outcome, stored
from .test_api_write_and_command_sweep import COMMAND_ROLE_EXPECTATIONS


@pytest.mark.parametrize('name', cases('settings'))
def test_valid_command_is_refused_for_everyone_else_then_accepted(command_prepared, name):  # noqa: F811
    check_command(command_prepared, name)


@pytest.mark.parametrize('kind', sorted(UNEXERCISED_COMMAND_KINDS))
def test_command_without_a_valid_request_here_still_asks_who_sent_it(command_worlds, kind):  # noqa: F811
    body = {'kind': kind, 'payload': {}}
    with command_worlds() as world:
        before = stored(world)
        actors = {'signed out': (world.anonymous, (401, 'AUTH_REQUIRED')), 'former member': (world.client(NONMEMBER), FORBIDDEN),
                  **{role: (world.client(LOCAL + role), FORBIDDEN) for role in s.ROLE_NAMES if role not in COMMAND_ROLE_EXPECTATIONS[kind]}}
        for who, (client, refusal) in actors.items():
            if kind.endswith(('.upload', '.add_files')):  # refused before anything is read about the sender
                refusal = (422, 'UPLOAD_MULTIPART')
            assert outcome(client.post('/api/commands', headers=headers(world, client), json=body)) == refusal, who
        assert changed(before, stored(world), ATTEMPT_RECORDS) == []
