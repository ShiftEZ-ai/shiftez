"""Every GET route and command kind is declared in the tables of the role and privacy sweeps.

The sweeps take minutes, so a pull request may leave them to main. These checks take a second and run for every change to
the API: they fail for a new route or command that no sweep covers."""
from contextlib import suppress
from pathlib import Path
import re

import pytest

from apps.api.commands import command_roles
from apps.api.errors import Problem
from apps.api.main import create_app
from apps.api.settings import Settings
from packages.contracts import schemas as s
from .api_command_cases import CASES
from .api_command_sweep import EXPECTED, FILES, UNEXERCISED_COMMAND_KINDS, VERSIONED, cases, wire
from .api_security_support import enumerate_command_kinds, enumerate_routes
from .test_api_get_role_privacy_sweep import GET_EXPECTATIONS, UNEXERCISED_GET_ROUTES
from .test_api_route_signed_out_sweep import PUBLIC_ROUTES

pytestmark = [pytest.mark.integration, pytest.mark.invariant(guards=("apps/api/", "packages/contracts/"))]


def test_every_authenticated_get_route_has_a_declared_expectation():
    # Only the registered routes are read: the lifespan never runs and the engine stays unopened.
    app = create_app(Settings(environment="test", database_url="sqlite:///:memory:"))
    enumerated_gets = {
        path for method, path, _ in enumerate_routes(app)
        if method == "GET" and ("GET", path) not in PUBLIC_ROUTES
    }
    missing = sorted(enumerated_gets - set(GET_EXPECTATIONS))
    stale = sorted(set(GET_EXPECTATIONS) - enumerated_gets)
    assert not missing, f"Unclassified GET route(s) missing security expectation: {missing}"
    assert not stale, f"Stale GET_EXPECTATIONS entries no longer in app: {stale}"

    # Every route whose rightful role does not get 200 must be explicitly justified in UNEXERCISED_GET_ROUTES.
    non_200 = {p for p, spec in GET_EXPECTATIONS.items() if spec.allowed_status != 200 or not spec.allowed}
    unexplained = sorted(non_200 - set(UNEXERCISED_GET_ROUTES))
    stale_unexercised = sorted(set(UNEXERCISED_GET_ROUTES) - non_200)
    assert not unexplained, f"GET routes not returning 200 must be listed in UNEXERCISED_GET_ROUTES: {unexplained}"
    assert not stale_unexercised, f"Stale UNEXERCISED_GET_ROUTES entries that now return 200: {stale_unexercised}"


def test_every_command_kind_has_a_valid_request_or_a_reason():
    kinds, exercised = enumerate_command_kinds(), {wire(name) for name in CASES}
    assert not exercised & set(UNEXERCISED_COMMAND_KINDS), 'a kind with a valid request needs no reason'
    assert not kinds - exercised - set(UNEXERCISED_COMMAND_KINDS), 'add a case to api_command_cases.py, or a reason'
    assert not (exercised | set(UNEXERCISED_COMMAND_KINDS)) - kinds, 'no such command kind'
    assert all(len(reason) > 20 for reason in UNEXERCISED_COMMAND_KINDS.values())
    assert sorted(name for file in (*FILES, 'settings') for name in cases(file)) == sorted(CASES), 'each case runs in one file'
    assert set(EXPECTED) | set(VERSIONED) <= set(CASES), 'an expectation without its case'
    # A bulk edit sends only these kinds, so none can write a settings version, however many rows it holds.
    assert not {wire(name) for name in VERSIONED} & set(s.BULK_ITEM_KINDS)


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
