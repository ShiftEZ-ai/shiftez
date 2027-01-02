"""Supervisor explanations must follow the proposal, even on a warm staffing index."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from apps.api.services import staffing, supervisor_options
from packages.domain import supervisor_reasons
from tests.rota_strategies import participant, policy, uid
from tests.test_closure_supervision import BACKUP, TRAINEE, USUAL, supervised


OTHER = uid('p3')


def _rota(*, qualified=False):
    data = supervised(minimum=False, backups=2 if qualified else 0, placed=range(4),
                      duties=('day', 'night', 'night', 'late'))
    data['availability'] = []
    data['policies'] = [policy('rest', {'kind': 'min_rest', 'hours': 11})]
    target, *others = data['shifts']
    for row in others:
        row['participants'] = [participant(row['id'], BACKUP, row['start'], row['end'])]
    seat = next(p for p in target['participants'] if p['person_id'] == TRAINEE)
    seat['segments'] = [{'start': seat['start'], 'end': '2027-06-14T10:00:00+00:00'},
                        {'start': '2027-06-14T12:00:00+00:00', 'end': seat['end']}]
    return data


def _choices(data, target, index, visible):
    return supervisor_options._choices(data, target['id'], TRAINEE, visible,
                                       {'grants': True, 'planner': True}, index=index)


@pytest.mark.parametrize('qualified', [False, True])
def test_explanations_walk_the_proposal_at_most_once(monkeypatch, qualified):
    data = _rota(qualified=qualified)
    target = data['shifts'][0]
    if qualified:
        data['shifts'][-1]['closed'] = True
    pool_context = supervisor_options.supervision_pool_context
    visits = []

    class CountedShifts(list):
        def __iter__(self):
            for row in super().__iter__():
                visits.append(row['id'])
                yield row

    def counted(*args):
        context, proposed = pool_context(*args)
        context['shifts'] = CountedShifts(context['shifts'])
        return context, proposed

    monkeypatch.setattr(supervisor_options, 'supervision_pool_context', counted)
    result = _choices(data, target, None, {USUAL, BACKUP, OTHER})
    assert result['eligible_ids'] == ([USUAL, BACKUP, OTHER] if qualified else [USUAL])
    assert all(len(row['intervals']) == 2 for row in result['decisions'])
    assert len(visits) <= (0 if qualified else len(data['shifts']))


def _seed_warm_index(monkeypatch, data):
    # Seed only the database-derived cache boundary. Use the real checkout and proposal projection.
    shifts = data['shifts']
    key = (None,) * 8 + ((len(shifts),),)
    index = staffing.people_index(data)
    entry = dict(source=data, base_index=index, shifts_by_id={s['id']: s for s in shifts},
                 booked_type_ids=set(data['types']), booked_location_ids=set(data['locations']),
                 booked_service_ids=set(data['services']), cached_at=None, event_window=None,
                 has_recurring_events=False)
    monkeypatch.setattr(staffing, '_staffing_index_key', lambda *args: (key, None))
    monkeypatch.setattr(staffing, '_STAFFING_INDEX_CACHE', {key: entry})
    return index


@pytest.mark.parametrize('change', ['reorder', 'retime', 'create', 'override'])
def test_warm_refusals_match_the_standalone_scan(monkeypatch, change):
    data = _rota()
    saved, first, second, late = data['shifts']
    data['policies'].extend([
        policy('days', dict(kind='max_consecutive_duty_days', maximum=1, assignment_type_ids=list(data['types']))),
        policy('run', dict(kind='rest_after_duty_run', run_days=1, hours=11, assignment_type_ids=[uid('day')])),
    ])
    if change == 'override':
        data['policies'].append(policy('override', dict(kind='min_rest', hours=12), {'person_id': BACKUP},
                                       overrides=[data['policies'][0]['id']]))
    if change == 'create':
        data['shifts'].remove(saved)
        data['focus_ids'].remove(saved['id'])
    target = deepcopy(saved)
    if change == 'retime':
        for row in [target, *target['participants']]:
            for part in [row, *row.get('segments', [])]:
                for field in ('start', 'end'):
                    part[field] = part[field].replace('2027-06-14', '2027-06-15')
    target['type_snapshot']['definition']['supervision']['trainees_per_supervisor'] = 1
    hidden = next(p for p in target['participants'] if p['person_id'] == OTHER)
    hidden.update(participation='trainee', supervisor_person_id=USUAL)
    # The two nights tie. An unchanged start keeps the warm index's old tie order.
    own = [target, second, first, late] if change == 'reorder' else None
    original = deepcopy((data, target))
    base = _seed_warm_index(monkeypatch, data)
    base_duties = deepcopy(base['duties'])
    source, index = staffing.cached_supervisor_context(
        None, None, SimpleNamespace(**data['workspace']), own, target, is_new_target=change == 'create')
    if change == 'override':
        assert index['personal'] is None
    if change == 'reorder':
        assert index['order'][first['id']] < index['order'][second['id']]
    duties = deepcopy(index['duties'])
    scan = supervisor_reasons._candidate_entries
    checked = []

    def compare(context, proposed, pid, **kwargs):
        expected = scan(context, proposed, pid)
        actual = scan(context, proposed, pid, **kwargs)
        assert actual == expected
        assert all(x[0] is y[0] and x[1] is y[1] for x, y in zip(actual, expected, strict=True))
        checked.append(pid)
        return actual

    monkeypatch.setattr(supervisor_reasons, '_candidate_entries', compare)
    visible = {USUAL, BACKUP}
    actual = _choices(source, target, index, visible)
    assert checked == [USUAL, BACKUP]
    assert [row['supervisor_person_id'] for row in actual['decisions']] == [USUAL, BACKUP]
    assert actual['eligible_ids'] == []
    codes = [[r['code'] for r in row['intervals'][0]['reasons']] for row in actual['decisions']]
    assert codes[0] == ['CAPACITY_FULL']
    assert 'GRANT_MISSING' in codes[1] and 'MIN_REST' in codes[1]
    assert ('CONSECUTIVE_DUTY_DAYS' if change == 'retime' else 'REST_AFTER_DUTY_RUN') in codes[1]
    monkeypatch.setattr(supervisor_reasons, '_candidate_entries', lambda ctx, t, pid, **kw: scan(ctx, t, pid))
    assert actual == _choices(source, target, None, visible)
    assert (data, target) == original
    assert duties == index['duties'] and base_duties == base['duties']
