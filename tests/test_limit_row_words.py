"""The Fix list's row for a maximum says what there is too much of, alone or beside a minimum (issue 4633), and what a record of
work outside the rota does to a line that counts only some days."""
import pytest

from .test_rule_catalogue_api import approve, line, propose

HOURS, DUTIES = ('scheduled_hours', 3), ('duties', 1)
COUNTING = {'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}


def broken(h, *maximums, beside=False, **more):
    """The must-fix rows of a rota with two duties of four hours in one week. Each maximum: (measure, amount, kind of period)."""
    rows = []
    for measure, most, *period in maximums:
        kind = {'kind': period[0] if period else 'calendar_week'}
        numbers = {**({'min': {'value': 0, 'level': 'mandatory'}} if beside or period else {}), 'max': {'value': most, 'level': 'mandatory'}}
        rows.append(line(measure=measure, period={**kind, **(COUNTING if beside or period else {})}, numbers=numbers, **more))
    approve(h, propose(h, 'workload_limit', rows, catalogue_version=2)['record'])
    rota = h.workspace()
    for day in ('05', '06'):
        rota = h.shift(rota, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00')['workspace']
    findings = h.lifecycle(rota, 'validate')['validation']['findings']
    causes = h.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")['causes']
    return sorted(x['sentence'].split(') ')[-1] for x in causes if x['level'] == 'must'), {x['code'] for x in findings if x['severity'] == 'error'}


@pytest.mark.parametrize('beside', [False, True], ids=['a maximum alone', 'beside a minimum'])
@pytest.mark.parametrize('maximums,said', [
    ([HOURS], ['has too much clinic time.']), ([DUTIES], ['has too many duties.']), ([HOURS, DUTIES], ['has too many duties and clinic time.'])],
    ids=['hours', 'duties', 'both'])
def test_the_row_of_a_broken_maximum_says_what_is_too_much(h, maximums, said, beside):
    assert broken(h, *maximums, beside=beside) == (said, {{'scheduled_hours': 'MAX_HOURS', 'duties': 'MAX_DUTIES'}[m] for m, _ in maximums})


@pytest.mark.parametrize('limit,quota,said', [
    (HOURS, ('duties', 1, 'calendar_month'), 'has too many duties and clinic time.'),
    (HOURS, ('scheduled_hours', 3, 'calendar_month'), 'has too much clinic time.'),
    (DUTIES, ('duties', 1, 'calendar_month'), 'has too many duties.')], ids=['the other measure', 'hours twice', 'duties twice'])
def test_a_limit_beside_a_quota_is_worded_by_both_measures(h, limit, quota, said):
    sentences, codes = broken(h, limit, quota)
    assert codes == {{'scheduled_hours': 'MAX_HOURS', 'duties': 'MAX_DUTIES'}[limit[0]], 'QUOTA_ABOVE_MAXIMUM'} and sentences == [said]


@pytest.mark.parametrize('beside', [False, True], ids=['a maximum alone', 'beside a minimum'])
def test_a_record_outside_the_rota_is_named_where_a_line_cannot_count_it(h, beside):
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][0], 'kind': 'external_commitment', 'private_reason': 'Synthetic work',
                                                     'start': '2026-10-31T08:00:00+01:00', 'end': '2026-10-31T16:00:00+01:00'})
    said, codes = broken(h, ('scheduled_hours', 40), beside=beside, weekdays=[0, 1, 2, 3, 4])
    assert (said, codes) == (['has work recorded outside the rota that cannot be matched to this line.'], {'EXTERNAL_CLASSIFICATION_UNKNOWN'})
