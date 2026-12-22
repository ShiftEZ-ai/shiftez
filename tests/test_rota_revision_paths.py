"""Ways to change a rota that the one case per command does not take (see cache_freshness.py)."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from packages.contracts.schemas import INSTALLATION_ADMIN_ROLE
from .api_command_cases import CASES, REASON, at
from .api_command_sweep import wire
from .api_refusal_sweep import prepared  # noqa: F401
from .api_security_support import enumerate_command_kinds
from .cache_freshness import (NOT_CONTENT, NOT_THE_ROTA, OF_A_ROTA, OF_PUBLISHED_ROTAS, READS, Freshness, empty, points_at_a_rota,
                              revisions_rise)
from .command_freshness import NOT_PROVEN, worlds  # noqa: F401
from .governance_support import identity
from .test_published_changes import change


class Nothing:
    patches, environ = (), {}


@pytest.mark.parametrize('worlds', ['sqlite'], indirect=True)
def test_a_returned_change_set_is_withdrawn(prepared):  # noqa: F811
    """The approver has already sent the changes back, so withdrawing them only puts their rota away."""
    world, _ = prepared(lambda h: Nothing())
    h = world.setup
    empty(world)
    publication = h.publish(h.shift(h.workspace())['workspace'])['publication_id']
    shift, = h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']
    changed = change(h, publication, shift)
    h.command('coordinator', 'publication.changes.submit', {'reason': REASON}, publication, changed['workspace']['revision'])
    W = m.Workspace.__table__.c
    with world.owner.connect() as db:
        candidate = dict(db.execute(select(W.id, W.revision).where(W.base_publication_id == publication, W.status == 'submitted')).mappings().one())
    h.lifecycle(candidate, 'reopen', 'approver')
    pending = h.get('coordinator', f'/api/publications/{publication}/pending-changes')['workspace']

    def withdraw():
        with revisions_rise(world, 'publication.changes.withdraw after a return'):
            h.command('coordinator', 'publication.changes.withdraw', {'reason': REASON}, publication, pending['revision'])
    Freshness(world).after(withdraw, 'the withdrawal')


@pytest.mark.parametrize('worlds', ['sqlite', pytest.param('postgres', marks=pytest.mark.postgres)], indirect=True)
def test_a_rota_is_replaced_from_a_date(prepared):  # noqa: F811
    """The earlier publication stays current until that date: nothing changes in its rota, only how long it is in force."""
    world, _ = prepared(lambda h: Nothing())
    h = world.setup
    empty(world)
    first, second = h.seed['people'][:2]
    earlier = h.shift(h.workspace(), at(5), at(5, '12:00'), people=[first])['workspace']
    earlier = h.shift(earlier, at(9), at(9, '12:00'), people=[second])['workspace']
    trimmed = h.publish(earlier)['publication_id']
    later = h.workspace('Synthetic later rota', '2026-10-08', '2026-10-15')
    later = h.command('coordinator', 'workspace.resolve_overlap', {'reason': REASON, 'choice': 'replace_from', 'starts_on': '2026-10-08'},
                      later['id'], later['revision'])['workspace']
    later = h.shift(later, at(9), at(9, '12:00'), people=[first])['workspace']
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']

    def publish():
        with revisions_rise(world, 'workspace.publish from a date'):
            h.lifecycle(later, 'publish')
    Freshness(world, reads=READS + OF_PUBLISHED_ROTAS).after(publish, 'the replacement')
    P = m.Publication.__table__.c
    with world.owner.connect() as db:
        assert str(db.scalar(select(P.effective_until).where(P.id == trimmed))) == '2026-10-08'


@pytest.mark.parametrize('worlds', ['sqlite', pytest.param('postgres', marks=pytest.mark.postgres)], indirect=True)
def test_the_department_moves_to_another_time_zone(prepared):  # noqa: F811
    """No duty changes, but every day begins at another instant, for drafts and published rotas alike."""
    world, _ = prepared(lambda h: Nothing())
    h = world.setup
    empty(world)
    h.publish(h.shift(h.workspace(), at(5), at(5, '23:30'))['workspace'])
    h.shift(h.workspace('Synthetic later rota', '2026-10-11', '2026-10-18'), at(12), at(12, '23:30'))
    identity(h, 'synthetic_owner', ['admin', INSTALLATION_ADMIN_ROLE])  # the organisation's settings take both roles
    me = h.get('synthetic_owner', '/api/me')
    organisation, department = me['organisation'], me['department']
    assert organisation['timezone'] != 'Pacific/Auckland'

    def move():
        with revisions_rise(world, 'department.settings with another time zone'):
            h.command('synthetic_owner', 'department.settings', {'department_name': department['name'], 'department_revision': department['revision'],
                'organisation_name': organisation['name'], 'timezone': 'Pacific/Auckland', 'week_start': organisation['week_start'],
                'reason': REASON}, department['id'], organisation['revision'])
    Freshness(world, reads=READS + OF_PUBLISHED_ROTAS).after(move, 'the move')
    assert h.get('admin', '/api/me')['organisation']['timezone'] == 'Pacific/Auckland'


def test_every_command_kind_has_a_case_or_a_reason():
    kinds, cases = enumerate_command_kinds(), {wire(name) for name in CASES}
    assert kinds - cases == NOT_PROVEN.keys(), 'add a case to api_command_cases.py, or a reason to NOT_PROVEN'


def test_every_table_that_points_at_a_rota_is_classified():
    found = points_at_a_rota() | {'workspaces'}
    assert found - OF_A_ROTA.keys() - NOT_THE_ROTA.keys() == set(), 'say in tests/cache_freshness.py what this table is to a rota'
    assert (OF_A_ROTA.keys() | NOT_THE_ROTA.keys()) - found == set(), 'these tables are gone: take them off the list'
    columns = {f'{table}.{column.name}' for table in OF_A_ROTA for column in m.Base.metadata.tables[table].columns}
    assert NOT_CONTENT.keys() <= columns
