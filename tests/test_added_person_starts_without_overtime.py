"""Add on a published duty: overtime decided for the people already there never goes to the new person."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import aware
from .test_overtime_extra_cover import extra_type
from .test_reason_stays_with_its_person import FIRST, SECOND, change, errors, issued, rota, send, undo  # noqa: F401
from .test_resources_calendars import update
from .unit_seed import fast_publish, fast_shift, fast_workspace


def published(h, first, typ=None):
    """Person 0 holds the first duty with these fields (None: nobody does); person 2 already works the next day."""
    w = fast_workspace(h)
    w = fast_shift(h, w, *FIRST, typ=typ, people=[] if first is None else [
        {'person_id': h.seed['people'][0], 'start': FIRST[0], 'end': FIRST[1], **first}])['workspace']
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


def added_to_extra_cover(h, first, switch=None):
    """Add person 2 beside the first person (or on an empty duty, None); `switch`: the duty type changes after publishing."""
    ordinary = switch == 'to extra cover'
    typ = extra_type(h, requirements=[{'minimum': 1}] if first is not None else [], extra_cover=not ordinary)
    publication_id, one, _ = published(h, first, typ['id'])
    if switch:
        update(h, 'assignment_types', typ, definition={**typ['definition'], 'extra_cover': ordinary})
    return publication_id, change(h, publication_id, one, 'add', person=2)


@pytest.mark.parametrize('first, overtime', [({'overtime': True}, True), ({}, False), (None, False)],
                         ids=['overtime there', 'ordinary work there', 'empty duty'])
def test_extra_cover_keeps_the_overtime_of_the_place(rota, first, overtime):  # noqa: F811
    """As before, also where the check says that somebody is there as regular work."""
    h = rota
    new = h.seed['people'][2]
    publication_id, added = added_to_extra_cover(h, first)
    assert seat(h, added['workspace'], new)['overtime'] is overtime
    regular = {f['severity'] for f in added['validation']['findings'] if f['code'] == 'EXTRA_COVER_NOT_OVERTIME' and f['person_id'] == new}
    assert regular == (set() if overtime else {'warning'})
    assert send(h, publication_id, added)['workspace']['status'] == 'submitted'


def test_a_limit_on_overtime_counts_the_person_added_to_extra_cover(rota):  # noqa: F811
    h = rota
    new = h.seed['people'][2]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties',
              'comparison': 'maximum', 'amount': 0, 'overtime': 'only'}, {'person_id': new})
    publication_id, added = added_to_extra_cover(h, {'overtime': True})
    assert 'QUOTA_ABOVE_MAXIMUM' in errors(send(h, publication_id, added, status=422), new)


@pytest.mark.parametrize('switch, overtime', [('to extra cover', False), ('to an ordinary duty', True)])
def test_the_duty_as_it_was_published_decides_not_the_duty_type_of_today(rota, switch, overtime):  # noqa: F811
    h = rota
    _, added = added_to_extra_cover(h, {'overtime': True}, switch)
    assert seat(h, added['workspace'], h.seed['people'][2])['overtime'] is overtime


@pytest.mark.parametrize('first, blocked', [({'overtime': True}, True), ({}, False)], ids=['overtime there', 'ordinary work there'])
def test_the_list_counts_the_overtime_the_change_will_give(rota, first, blocked):  # noqa: F811
    from .test_added_person_has_own_role import listed
    h = rota
    new = h.seed['people'][2]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties',
              'comparison': 'maximum', 'amount': 0, 'overtime': 'only'}, {'person_id': new})
    publication_id, one, _ = published(h, first, extra_type(h, requirements=[{'minimum': 1}], extra_cover=True)['id'])
    row = listed(h, publication_id, one, new)
    assert ('QUOTA_ABOVE_MAXIMUM' in {f['code'] for f in row['findings']}, row['status'] == 'blocked') == (blocked, blocked)
