"""Cheap maintenance repins: client edit gates match the single-edit command roles."""
from pathlib import Path

from apps.api.commands import command_roles
from packages.contracts import schemas as s
from tests.generated_tables import generated_table


def _single_edit_roles():
    expected = {}
    for key, collection in s.BULK_COLLECTIONS.items():
        action = next((collection['actions'].get(name) for name in ('edit', 'update', 'update_dates', 'propose')
                       if collection['actions'].get(name)), None)
        if not action or not collection['fields']:
            continue
        payload = action.get('payload') or {'catalogue': key}
        expected[key] = sorted(command_roles(s.Command(kind=action['kind'], payload=payload)))
    return expected


def test_bulk_editable_kinds_match_single_edit_roles_for_every_role():
    """The generated Sheet and every single-edit gate use command-bus roles, for all ROLE_NAMES."""
    expected = _single_edit_roles()
    source = (Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src' / 'generated_tables.ts').read_text(encoding='utf-8')
    generated = generated_table('BULK_COLLECTIONS', source)
    for kind, roles in expected.items():
        action = next(name for name in ('edit', 'update', 'update_dates', 'propose')
                      if name in generated[kind]['actions'])
        actual = sorted(generated[kind]['actions'][action]['roles'])
        assert actual == roles, kind
        assert {role: role in actual for role in s.ROLE_NAMES} == {role: role in roles for role in s.ROLE_NAMES}
