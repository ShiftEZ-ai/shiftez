"""Commands about settings, rules, reviews and imported rotas, and the list of every command kind: each valid request is refused for everyone else, then accepted (see api_command_sweep.py)."""
from contextlib import suppress
from pathlib import Path
import re

import pytest

from apps.api.commands import command_roles
from apps.api.errors import Problem
from packages.contracts import schemas as s
from .api_command_cases import CASES
from .api_command_sweep import EXPECTED, FILES, FORBIDDEN, UNEXERCISED_COMMAND_KINDS, cases, check_command, wire
from .api_command_world import LOCAL, NONMEMBER
from .api_refusal_sweep import ATTEMPT_RECORDS, changed, headers, outcome, prepared, stored, worlds  # noqa: F401
from .api_security_support import enumerate_command_kinds
from .test_api_write_and_command_sweep import COMMAND_ROLE_EXPECTATIONS


@pytest.mark.parametrize('name', cases('settings'))
def test_valid_command_is_refused_for_everyone_else_then_accepted(prepared, name):  # noqa: F811
    check_command(prepared, name)


def test_every_command_kind_has_a_valid_request_or_a_reason():
    kinds, exercised = enumerate_command_kinds(), {wire(name) for name in CASES}
    assert not exercised & set(UNEXERCISED_COMMAND_KINDS), 'a kind with a valid request needs no reason'
    assert not kinds - exercised - set(UNEXERCISED_COMMAND_KINDS), 'add a case to api_command_cases.py, or a reason'
    assert not (exercised | set(UNEXERCISED_COMMAND_KINDS)) - kinds, 'no such command kind'
    assert all(len(reason) > 20 for reason in UNEXERCISED_COMMAND_KINDS.values())
    assert sorted(name for file in (*FILES, 'settings') for name in cases(file)) == sorted(CASES), 'each case runs in one file'
    assert set(EXPECTED) <= set(CASES), 'an expectation without its case'


@pytest.mark.parametrize('kind', sorted(UNEXERCISED_COMMAND_KINDS))
def test_command_without_a_valid_request_here_still_asks_who_sent_it(worlds, kind):  # noqa: F811
    body = {'kind': kind, 'payload': {}}
    with worlds() as world:
        before = stored(world)
        actors = {'signed out': (world.anonymous, (401, 'AUTH_REQUIRED')), 'former member': (world.client(NONMEMBER), FORBIDDEN),
                  **{role: (world.client(LOCAL + role), FORBIDDEN) for role in s.ROLE_NAMES if role not in COMMAND_ROLE_EXPECTATIONS[kind]}}
        for who, (client, refusal) in actors.items():
            if kind.endswith(('.upload', '.add_files')):  # refused before anything is read about the sender
                refusal = (422, 'UPLOAD_MULTIPART')
            assert outcome(client.post('/api/commands', headers=headers(world, client), json=body)) == refusal, who
        assert changed(before, stored(world), ATTEMPT_RECORDS) == []


# Written like a command and given a role, but never sent as one: audit names of other routes, and names of permissions.
NOT_COMMANDS = {'account.first_sign_in', 'account.invite_accepted', 'account.password_change', 'account.password_reset',
                'catalogue.department', 'catalogue.programmes', 'catalogue.read', 'score_check.add_missing', 'session.logout'}


def test_no_command_name_in_the_product_is_missing_from_the_sweep():
    """The enumeration reads the dispatcher; families it hands to a service are listed by hand and checked here."""
    root, names = Path(__file__).resolve().parents[1], set()
    for path in (*(root / 'apps/api').rglob('*.py'), *(root / 'apps/web/src').rglob('*.ts')):
        names |= set(re.findall(r"""['"]([a-z][a-z_]*(?:\.[a-z][a-z_]*){1,3})['"]""", path.read_text(encoding='utf-8')))
    missing = set()
    for name in names - enumerate_command_kinds() - NOT_COMMANDS:
        if name.endswith(('.js', '.ts')) or name.startswith('identity.display'):
            continue
        with suppress(Problem):  # no role may send it: not a command
            command_roles(s.Command(kind=name))
            missing.add(name)
    assert not missing, 'add the kind to enumerate_command_kinds and give it a case'
