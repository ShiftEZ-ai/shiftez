"""A hypothetical fill is judged by its errors alone: the work of one trial, and the same answer as a full check."""
import copy

import pytest

from packages.domain import candidate_evidence, patterns, validation
from tests.test_fix_list_open_place_limits import _policy, _snapshot, _uid, _weekends_policy
from tests.test_supervision_continuity import _continuity_data, _uid as continuity_uid

WARN_ONLY = {
    'Rest together': {'kind': 'days_off_run', 'minimum': 2},
    'Whole weekends': {'kind': 'weekend_shape', 'shape': 'complete'},
    'Keep apart': {'kind': 'together_apart', 'mode': 'apart', 'person_ids': [_uid('person-0'), _uid('person-1')]},
    'Prefer few duties': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'},
}


def _draft(open_days=(17, 24), people=3):
    """Everybody already worked one weekend, the most allowed, so every open Saturday needs a trial per person."""
    def saturday(name, day, booked):
        return {'id': _uid(name), 'start': f'2026-10-{day:02}T08:00:00+02:00',
                'end': f'2026-10-{day:02}T12:00:00+02:00', 'people': booked}
    everybody = [_uid(f'person-{n}') for n in range(people)]
    return _snapshot([f'Clinician {n}' for n in range(people)], shifts=[
        saturday('worked', 3, everybody), *(saturday(f'open-{day}', day, []) for day in open_days)], policies=[
        _weekends_policy(),
        _policy('Rest', {'kind': 'min_rest', 'hours': 11}),
        _policy('Daily', {'kind': 'max_duties', 'maximum': 1, 'window': 'day'}),
        _policy('Closed early', {'kind': 'restriction'}, scope={'person_id': everybody[0], 'weekdays': [0]}),
        *(_policy(name, rule, severity='advisory') for name, rule in WARN_ONLY.items())])


def _checked(monkeypatch, data, *, full=False):
    """The check, and how often its trials ran each piece of work. `full`: every trial runs and compares everything."""
    work = dict(trials=0, warn_only_reports=0)
    evaluate, before = validation.evaluate, copy.deepcopy(data)
    compare = candidate_evidence.new_candidate_findings

    shapes = patterns.evaluate_shapes

    def reported(*args, **kwargs):
        work['warn_only_reports'] += 1
        return shapes(*args, **kwargs)

    def trial(*args, **kwargs):
        work['trials'] += 1
        if full:
            kwargs.pop('_errors_only', None)
        return evaluate(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(validation, 'evaluate', trial)
        patch.setattr(patterns, 'evaluate_shapes', reported)
        if full:
            patch.setattr(candidate_evidence, 'new_candidate_findings', lambda a, b, **_: compare(a, b))
        result = evaluate(data)
    assert data == before
    return result, work


def _named(result):
    return {row['shift_id']: row['cause']['limit_blocks'] for row in validation.finding_observations(result)
            if (row.get('cause') or {}).get('limit_blocks')}


def test_each_trial_leaves_out_work_that_cannot_stop_anybody(monkeypatch):
    few, small = _checked(monkeypatch, _draft((17,)))
    many, large = _checked(monkeypatch, _draft((10, 17, 24, 31)))
    assert (len(_named(few)), len(_named(many))) == (1, 4)
    assert (small['trials'], large['trials']) == (3, 12), 'Every eligible person is still tried before a limit is named'
    # Only the check itself reports warnings, whatever the number of trials.
    assert small['warn_only_reports'] == large['warn_only_reports'] == 1


@pytest.mark.parametrize('case', ['blocked', 'one_free', 'booked_beside'])
def test_findings_equal_the_full_trials(monkeypatch, case):
    data = _draft()
    if case == 'one_free':
        data['shifts'][0]['participants'].pop()
    elif case == 'booked_beside':
        row = data['shifts'][1]
        row['participants'] = [{**data['shifts'][0]['participants'][1], 'id': _uid('beside'), 'shift_id': row['id'],
                                'start': row['start'], 'end': row['end']}]
        row['type_snapshot']['definition']['requirements'][0]['minimum'] = 2
    actual, work = _checked(monkeypatch, data)
    expected, full = _checked(monkeypatch, data, full=True)
    assert actual == expected
    assert work['trials'] == full['trials'] > 0
    assert full['warn_only_reports'] == full['trials'] + 1
    assert any(row['severity'] == 'warning' for row in validation.finding_observations(actual))
    assert bool(_named(actual)) is (case != 'one_free')


def test_an_errors_only_check_has_every_error_of_the_full_check():
    data = _draft()
    data['shifts'][1]['participants'] = [{**data['shifts'][0]['participants'][0], 'id': _uid('second-weekend'),
                                          'shift_id': data['shifts'][1]['id'], 'start': data['shifts'][1]['start'],
                                          'end': data['shifts'][1]['end']}]
    full, errors = (validation.evaluate(data, explain_findings=False, _errors_only=only) for only in (False, True))

    def stopping(result):
        return [row for row in validation.finding_observations(result) if row['severity'] == 'error']
    assert stopping(errors) == stopping(full)
    assert 'QUOTA_ABOVE_MAXIMUM' in {row['code'] for row in stopping(full)}
    assert errors['warning_count'] < full['warning_count']


@pytest.mark.parametrize('severities', [('mandatory',), ('advisory', 'mandatory'), ('advisory',)], ids='+'.join)
def test_an_errors_only_check_keeps_mandatory_supervision_continuity(h, severities):
    """One pairing in the first week leaves the trainee's later four-week windows without their supervisor."""
    day = '2027-01-02'
    data, *_ = _continuity_data(h, shift_days=[day], pre_pairs={day: continuity_uid('sup', 1)}, rotations=[
        {'rotation_type_id': _uid('rotation-type'), 'starts_on': '2027-01-01', 'ends_on': '2027-04-01'}])
    [rule] = data['policies']
    data['policies'] = [{**rule, 'id': _uid(f'continuity-{severity}'), 'name': f'Continuity {severity}',
                         'definition': {**rule['definition'], 'severity': severity}} for severity in severities]
    full, errors = ([row for row in validation.finding_observations(
        validation.evaluate(data, explain_findings=False, _errors_only=only))
        if row['code'] == 'SUPERVISION_CONTINUITY'] for only in (False, True))
    assert {(row['rule_id'], row['severity']) for row in full} == {
        (_uid(f'continuity-{severity}'), 'error' if severity == 'mandatory' else 'warning') for severity in severities}

    def stopping(rows):
        return [row for row in rows if row['severity'] == 'error']
    assert stopping(errors) == stopping(full)
    assert len(stopping(errors)) == severities.count('mandatory')
