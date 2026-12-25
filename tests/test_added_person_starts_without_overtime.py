"""Add on a published duty: overtime decided for the people already there never goes to the new person."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import aware
from .test_overtime_extra_cover import extra_type
from .test_reason_stays_with_its_person import FIRST, SECOND, change, errors, issued, rota, send, undo  # noqa: F401
from .unit_seed import fast_publish, fast_shift, fast_workspace


def published(h, first, typ=None):
    """Person 0 holds the first duty with these fields; person 2 already works the next day."""
    w = fast_workspace(h)
    w = fast_shift(h, w, *FIRST, typ=typ, people=[{'person_id': h.seed['people'][0], 'start': FIRST[0], 'end': FIRST[1], **first}])['workspace']
    w = fast_shift(h, w, *SECOND, people=[h.seed['people'][2]])['workspace']
    return issued(h, fast_publish(h, w)['publication_id'])


def seat(h, workspace, person_id):
    fields = ('participation', 'overtime', 'fixed', 'team_lead', 'supervisor_person_id', 'segments')
    with transaction(h.app.state.engine) as db:
        [row] = [seat for duty, seat in db.execute(select(m.Shift, m.Assignment).join(
            m.Assignment, m.Assignment.shift_id == m.Shift.id).where(m.Shift.workspace_id == workspace['id']))
            if seat.person_id == person_id and aware(duty.start) == aware(FIRST[0])]
        return {key: getattr(row, key) for key in fields}


@pytest.mark.parametrize('first', [{'overtime': True}, {'fixed': True}], ids=['overtime', 'kept in place'])
def test_an_added_person_starts_without_overtime_and_the_first_one_stays_as_they_are(rota, first):  # noqa: F811
    h = rota
    publication_id, one, _ = published(h, first)
    held = one['participants'][0]
    added = change(h, publication_id, one, 'add', person=2)
    new = seat(h, added['workspace'], h.seed['people'][2])
    assert new == {'participation': 'staff', 'overtime': False, 'fixed': False, 'team_lead': False,
                   'supervisor_person_id': None, 'segments': []}
    stays = seat(h, added['workspace'], held['person_id'])
    assert {key: stays[key] for key in first} == first
    again = undo(h, publication_id, added, added)
    assert [row['participants'] for row in h.detail(again['workspace'])['shifts'] if len(row['participants']) > 1] == []


def test_an_hours_limit_without_overtime_counts_the_added_duty(rota):  # noqa: F811
    """The first person works overtime there; for the new one it is an ordinary duty, the second in a week that allows one."""
    h = rota
    new = h.seed['people'][2]
    h.policy({'kind': 'max_hours', 'hours': 4, 'window': 'week', 'include_overtime': False}, {'person_id': new})
    publication_id, one, _ = published(h, {'overtime': True})
    added = change(h, publication_id, one, 'add', person=2)
    assert 'MAX_HOURS' in errors(send(h, publication_id, added, status=422), new)


def test_a_person_added_to_extra_cover_gets_the_warning_and_the_change_can_be_sent(rota):  # noqa: F811
    h = rota
    new = h.seed['people'][2]
    publication_id, one, _ = published(h, {'overtime': True}, extra_type(h, requirements=[{'minimum': 1}])['id'])
    added = change(h, publication_id, one, 'add', person=2)
    assert {f['severity'] for f in added['validation']['findings']
            if f['code'] == 'EXTRA_COVER_NOT_OVERTIME' and f['person_id'] == new} == {'warning'}
    assert send(h, publication_id, added)['workspace']['status'] == 'submitted'
