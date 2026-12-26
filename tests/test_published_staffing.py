"""Staff read the staffing of their published duties as it was published; coordinators read it as it stands now."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction


def at(day, hour):
    return f'2026-10-{day:02d}T{hour:02d}:00:00+02:00'


def approval_ends(h, person, day):
    """The person's approval for the first clinic ends: from that day on they no longer count there."""
    with transaction(h.app.state.engine) as db:
        row = db.scalar(select(m.Eligibility).where(m.Eligibility.person_id == person, m.Eligibility.service_id == h.seed['services'][0]))
        target, revision = row.id, row.revision
    h.command('credentialer', 'eligibility.end', {'ends_on': day, 'reason': 'Synthetic approval change'}, target=target, revision=revision)


def made_inactive(h, person, _):
    row = next(p for p in h.get('admin', '/api/catalogues?include=people')['people'] if p['id'] == person)
    h.configure('people', {'display_name': row['display_name'], 'active': False}, person, row['revision'])


def duty_asks_for_three(h, *_):
    row = next(t for t in h.get('admin', '/api/catalogues?include=assignment_types')['assignment_types'] if t['name'] == 'Duty for 2')
    h.configure('assignment_types', {'name': row['name'], 'starts_on': '2020-01-01',
                'definition': {'extra_cover': True, 'requirements': [{'minimum': 3}]}}, row['id'], row['revision'])


def duty_for(h, people):
    """A duty type for so many people that may be published with a place still open."""
    return h.configure('assignment_types', {'name': f'Duty for {people}', 'starts_on': '2020-01-01',
                       'definition': {'extra_cover': True, 'requirements': [{'minimum': people}]}})['record']['id']


@pytest.mark.parametrize('part, needed, planned, missing, status', [
    ([(2, 2, 2), (2, 1, 2), (2, 2, 2)], 2, 2, 0, 'covered'),   # divided by the check, planned in full
    ([(2, 1, 1), (2, 0, 1)], 2, 1, 1, 'gap'),
    ([(1, 1, 1), (2, 2, 2)], 2, 2, 0, 'covered'),               # the second person is there only when two are needed
    ([(0, 1, 1)], 0, 1, 0, 'not_staffed'),
])
def test_one_row_says_what_was_planned_for_the_whole_duty(part, needed, planned, missing, status):
    from packages.domain.coverage import planned_places

    duty = {'id': 'duty', 'start': at(26, 8), 'end': at(26, 16)}
    rows = [{'shift_id': 'duty', 'start': str(n), 'end': str(n + 1), 'required': need, 'available_eligible': there, 'scheduled': on,
             'status': 'gap' if there < need else 'covered', 'places_needed': need} for n, (need, there, on) in enumerate(part)]
    row = planned_places(duty, rows)
    assert (row['start'], row['end']) == (duty['start'], duty['end'])
    assert (row['places_needed'], row['scheduled'], row['places_open'], row['status']) == (needed, planned, missing, status)
    assert row['places_filled'] == needed - missing and row['available_eligible'] == planned


@pytest.mark.parametrize('stored', ['covered', 'gap'])
def test_extra_cover_with_a_place_open_is_no_gap(stored):
    from packages.domain.coverage import planned_places

    duty = {'id': 'duty', 'start': at(26, 8), 'end': at(26, 16), 'type_snapshot': {'definition': {'extra_cover': True}}}
    row = planned_places(duty, [{'required': 3, 'scheduled': 2, 'status': stored}])
    assert (row['places_needed'], row['scheduled'], row['places_open'], row['status']) == (3, 2, 1, 'covered')


@pytest.mark.parametrize('change, live', [
    (approval_ends, [('05', 2, 1, 'covered'), ('06', 3, 2, 'covered')]),
    (made_inactive, [('05', 2, 1, 'covered'), ('06', 3, 2, 'covered')]),
    (duty_asks_for_three, [('05', 3, 1, 'covered'), ('06', 3, 1, 'covered')]),
])
def test_staff_read_the_published_figure_and_coordinators_the_live_one(h, change, live):
    own, peer = h.seed['people'][:2]
    rota = h.shift(h.workspace('Synthetic duties'), at(5, 8), at(5, 12), people=[own, peer], typ=duty_for(h, 2))['workspace']
    rota = h.shift(rota, at(6, 8), at(6, 12), people=[own, peer], typ=duty_for(h, 3))['workspace']
    path = f"/api/publications/{h.publish(h.lifecycle(rota, 'validate')['workspace'])['publication_id']}/coverage"

    def read(role):
        rows = h.get(role, path)['evaluation']['coverage']
        return [(r['start'][8:10], r['places_needed'], r['places_open'], r['status']) for r in sorted(rows, key=lambda r: r['start'])]

    published = [('05', 2, 0, 'covered'), ('06', 3, 1, 'covered')]  # extra cover may stay open: no gap
    assert read('staff') == read('coordinator') == published
    before = h.get('staff', path)['evaluation']
    change(h, peer, '2026-10-05')
    assert read('coordinator') == live
    assert h.get('staff', path)['evaluation'] == before
    assert h.get('staff', path)['issued']['valid'] is True  # as the check at publication said
