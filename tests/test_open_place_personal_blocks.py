"""Personal blockers for parallel open duties must match independent placement trials."""
from copy import deepcopy

import pytest

from packages.domain import validation
from packages.domain.score import schedule_score

from .test_fix_list_open_place_limits import _policy, _snapshot, _uid, _weekends_policy

PERSON = _uid('person-0')
PLACES = [_uid('first'), _uid('second')]


def _draft():
    booked = {'id': _uid('worked'), 'people': [PERSON],
              'start': '2026-10-17T06:00:00+02:00', 'end': '2026-10-17T10:00:00+02:00'}
    places = [{'id': sid, 'start': '2026-10-17T11:00:00+02:00', 'end': '2026-10-17T15:00:00+02:00',
               'people': [_uid(f'person-{i}')]} for i, sid in enumerate(PLACES, 1)]
    data = _snapshot(('A', 'B', 'C'), shifts=[booked, *places], policies=[
        _policy('Rest', {'kind': 'min_rest', 'hours': 11}),
        _policy('Daily', {'kind': 'max_duties', 'maximum': 1, 'window': 'day'}),
    ])
    data['eligibilities'] = data['eligibilities'][:1]
    for row in data['shifts'][1:]:
        row['type_snapshot']['definition']['requirements'][0]['target'] = 1
    return data


def _check(monkeypatch, data, expected):
    before = deepcopy(data)
    calls = []
    evaluate = validation.evaluate

    def trial(*args, **kwargs):
        calls.append(kwargs['session_focus'])
        return evaluate(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(validation, 'evaluate', trial)
        # Asking for every quota subject forces independent trials on this quota-free draft.
        canonical = evaluate(dict(data, quota_subjects=set(data['people'])), session_parts=True)
        assert {sid for sessions in calls for sid in sessions} == set(PLACES)
        calls.clear()
        actual = evaluate(data, session_parts=True)
    assert calls == [{sid} for sid in expected]
    assert actual == canonical
    assert schedule_score(data, actual) == schedule_score(data, canonical)
    assert data == before
    return [row for row in validation.finding_observations(actual)
            if row['code'] in {'COVERAGE_GAP', 'COVERAGE_TARGET'} and row['shift_id'] in PLACES]


def test_open_duties_keep_all_limits_through_edit_and_undo(monkeypatch):
    data = _draft()
    for cancelled in (False, True, False):
        data['shifts'][0]['cancelled'] = cancelled
        rows = _check(monkeypatch, data, [] if cancelled else PLACES[:1])
        assert [(r['shift_id'], r['code']) for r in rows] == [
            (sid, code) for sid in PLACES for code in ('COVERAGE_GAP', 'COVERAGE_TARGET')]
        for row in rows:
            if cancelled:
                assert 'limit_blocks' not in row['cause']
            else:
                assert row['cause']['limit_blocks'] == {
                    'eligible_people': 1,
                    'limits': [{'name': name, 'rule_id': _uid(f'policy-{name}'), 'count': 1, 'personal': False}
                               for name in ('Daily', 'Rest')],
                }


@pytest.mark.parametrize('case', [
    'revision', 'start', 'location', 'services', 'participant', 'unavailable', 'overlap', 'override',
    'overtime', 'external', 'scope', 'dated', 'series', 'partial-focus', 'budget', 'session', 'quota',
    'lead', 'extra-cover', 'amendment',
])
def test_uncertain_equivalence_runs_both_trials(monkeypatch, case):
    data = _draft()
    worked, first, second = data['shifts']
    person = second['participants'][0]
    if case == 'revision':
        second['type_revision'] += 1
    elif case == 'start':
        second['start'] = person['start'] = '2026-10-17T11:30:00+02:00'
    elif case == 'location':
        room = _uid('room')
        data['locations'][room] = dict(data['locations'][second['location_id']], id=room)
        second['location_id'] = room
    elif case == 'services':
        service = _uid('other')
        data['services'][service] = dict(next(iter(data['services'].values())), id=service)
        data['eligibilities'].append(dict(data['eligibilities'][0], id=_uid('grant'), service_id=service))
        second['service_ids'] = [service]
    elif case == 'participant':
        second['participants'].clear()
    elif case == 'unavailable':
        data['availability'].append({'id': _uid('away'), 'person_id': person['person_id'], 'kind': 'recorded_leave',
                                     'start': second['start'], 'end': second['end']})
    elif case == 'overlap':
        worked['start'] = worked['participants'][0]['start'] = first['start']
        worked['end'] = worked['participants'][0]['end'] = first['end']
    elif case == 'override':
        person['override_reason'] = 'Synthetic reason'
    elif case == 'overtime':
        person['overtime'] = True
    elif case == 'external':
        data['availability'].append({'id': _uid('other-duty'), 'person_id': PERSON, 'kind': 'external_commitment',
                                     'start': '2026-10-16T08:00:00+02:00', 'end': '2026-10-16T12:00:00+02:00'})
    elif case == 'scope':
        data['policies'][0]['definition']['scope']['person_ids'] = [PERSON]
    elif case == 'dated':
        data['policies'][0]['starts_on'] = '2026-10-18'
    elif case == 'series':
        second['series_id'] = _uid('series')
    elif case == 'partial-focus':
        data['focus_ids'].remove(worked['id'])
    elif case == 'budget':
        data['_check_budget'] = lambda: None
    elif case == 'session':
        data['policies'].append(_policy('Capacity', {'kind': 'maximum_participants', 'maximum': 1}))
    elif case == 'quota':
        data['policies'].append(_weekends_policy())
    elif case == 'lead':
        for shift in (first, second):
            shift['type_snapshot']['definition']['lead'] = {'minimum': 0, 'maximum': 1}
    elif case == 'extra-cover':
        for shift in (first, second):
            shift['type_snapshot']['definition'].update(extra_cover=True, extra_cover_unfilled='gap')
    elif case == 'amendment':
        data.update(_published_session_checks=set(data['focus_ids']), person_rule_subjects={PERSON})
    repeat = 2 if case in {'partial-focus', 'amendment'} else 1
    _check(monkeypatch, data, [sid for sid in PLACES for _ in range(repeat)])


def test_successful_trials_are_never_shared(monkeypatch):
    data = _draft()
    # The fast proof leaves equality to the validator, which permits exactly eight hours.
    data['policies'] = [_policy('Hours', {'kind': 'max_hours', 'hours': 8, 'window': 'day'})]
    rows = _check(monkeypatch, data, PLACES)
    assert len(rows) == 4 and all('limit_blocks' not in row['cause'] for row in rows)


def test_cancel_during_second_trial(monkeypatch):
    data = _draft()
    evaluate = validation.evaluate
    current = None

    def budget():
        if current == {PLACES[1]}:
            raise TimeoutError('cancelled')

    def trial(*args, **kwargs):
        nonlocal current
        current = kwargs['session_focus']
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(validation, 'evaluate', trial)
    with pytest.raises(TimeoutError, match='cancelled'):
        evaluate(dict(data, _check_budget=budget))
