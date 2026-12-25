"""Add and Replace on a published duty: overtime decided for the people already there never goes to the new person."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import aware
from .test_fill_options import options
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


def replaced(h, publication_id, one, after=None):
    return change(h, publication_id, one, 'replace', person=2, after=after)


def test_whoever_replaces_somebody_on_overtime_starts_without_it_and_undo_restores_it(rota):  # noqa: F811
    h = rota
    publication_id, one, _ = published(h, {'overtime': True})
    first, _, new = h.seed['people']
    changed = replaced(h, publication_id, one)
    assert seat(h, changed['workspace'], new)['overtime'] is False and changed['change']['overtime_left'] is True
    undone = undo(h, publication_id, changed, changed)
    assert seat(h, undone['workspace'], first)['overtime'] is True


def test_an_hours_limit_without_overtime_counts_the_replaced_duty_in_the_list_and_in_the_change(rota):  # noqa: F811
    """The list and the change answer alike: on this duty the new person works ordinary hours."""
    h = rota
    new = h.seed['people'][2]
    h.policy({'kind': 'max_hours', 'hours': 4, 'window': 'week', 'include_overtime': False}, {'person_id': new})
    publication_id, one, _ = published(h, {'overtime': True})
    ready = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Prepare a change'}, target=publication_id)
    copy = next(row for row in ready['shifts'] if aware(row['start']) == aware(FIRST[0]))
    result = options(h, ready['workspace'], copy['id'], replace_assignment_id=copy['participants'][0]['id'])
    row = next(row for row in result['candidates'] if row['person_id'] == new)
    assert (row['status'], result['slot']['overtime']) == ('blocked', False) and 'MAX_HOURS' in {f['code'] for f in row['findings']}
    assert 'MAX_HOURS' in errors(send(h, publication_id, replaced(h, publication_id, one, ready), status=422), new)


def test_extra_cover_keeps_the_overtime_of_the_place_for_a_replacement(rota):  # noqa: F811
    h = rota
    publication_id, one, _ = published(h, {'overtime': True}, extra_type(h, requirements=[{'minimum': 1}])['id'])
    changed = replaced(h, publication_id, one)
    assert seat(h, changed['workspace'], h.seed['people'][2])['overtime'] is True and changed['change']['overtime_left'] is False
    # The permission is asked for the new person, as for anybody on extra cover.
    assert {f['person_id'] for f in changed['validation']['findings'] if f['code'] == 'OVERTIME_NOT_ALLOWED'} == {h.seed['people'][2]}


@pytest.mark.parametrize('kind', ['add', 'replace'])
@pytest.mark.parametrize('extra', [True, False], ids=['extra cover', 'ordinary duty'])
def test_the_list_checks_the_overtime_that_the_change_stores(rota, kind, extra):  # noqa: F811
    h = rota
    typ = extra_type(h, requirements=[{'minimum': 1}], extra_cover=extra)['id']
    publication_id, one, _ = published(h, {'overtime': True}, typ)
    ready = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Prepare a change'}, target=publication_id)
    copy = next(row for row in ready['shifts'] if aware(row['start']) == aware(FIRST[0]))
    place = {'replace_assignment_id': copy['participants'][0]['id']} if kind == 'replace' else {}
    checked = options(h, ready['workspace'], copy['id'], **place)['slot']['overtime']
    stored = seat(h, change(h, publication_id, one, kind, person=2, after=ready)['workspace'], h.seed['people'][2])['overtime']
    assert checked is stored is extra
