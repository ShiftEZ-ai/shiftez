"""Only a complete review of the selected range can authorize a draft edit."""
from .test_client_dates_roles import run

OPENING = dict(calendar_id='calendar', date_set_id='dates', from_on='2026-10-04', until_on='2026-10-06')
SEAT = dict(person_id='person', source='recurring', fixed=False)
ROW = dict(calendar_id='calendar', date_set_id='dates', occurrence_on='2026-10-04', series_id='series',
           shift_id='shift', start='2026-10-04T09:00:00Z', end='2026-10-04T11:00:00Z',
           action='close', reasons=[], participants=[SEAT])
VALIDATION = dict(valid=True, error_count=0, warning_count=1)


def plan(*rows, **changes):
    actions = [row['action'] for row in rows]
    counts = dict(closed_count=actions.count('close'), reopened_count=actions.count('reopen'),
                  review_count=actions.count('review'))
    return {**dict(preview=True, committed=False, source_revision=2, source_fingerprint='proof',
                   opening_impact=rows, counts=counts, validation=VALIDATION), **changes}


def accepts(client_modules, *plans):
    return run(client_modules, 'opening_checks.js',
               'input.plans.map(p=>m.validOpeningPreview(p,input.opening,2))', dict(plans=plans, opening=OPENING))


def test_protected_people_on_later_rows_can_only_be_reviewed(client_modules):
    first = [dict(ROW, shift_id=f'shift-{i}', series_id=f'series-{i}') for i in range(20)]
    assert accepts(client_modules, plan(*first, ROW)) == [True]
    for change in [dict(fixed=True), dict(source='manual'), dict(source=None)]:
        row = dict(ROW, participants=[SEAT, dict(SEAT, **change, person_id='second')])
        review = dict(row, action='review', reasons=['ASSIGNMENT_FIXED' if change.get('fixed') else 'SERIES_MODIFIED'])
        assert accepts(client_modules, plan(*first, row), plan(*first, dict(row, action='reopen')),
                       plan(*first, review), plan(review)) == [False, False, True, True]


def test_validation_source_and_date_bounds(client_modules):
    invalid = [plan(ROW, validation=summary) for summary in [
        None, {}, dict(valid=True, error_count=0), dict(valid=True, warning_count=1),
        dict(VALIDATION, warning_count=-1), dict(VALIDATION, warning_count=0.5),
        dict(VALIDATION, error_count='0'), dict(VALIDATION, valid=False)]]
    invalid.extend(plan(dict(ROW, occurrence_on=day)) for day in ['2026-10-03', OPENING['until_on'], None])
    invalid.extend([plan(ROW, counts={}), plan(ROW, source_revision=1), plan(ROW, source_fingerprint=' '),
                    plan(ROW, committed=True), plan(dict(ROW, date_set_id='different')), plan(ROW, ROW),
                    plan(dict(ROW, reasons=['ASSIGNMENT_LOCKED'])), plan(dict(ROW, end=ROW['start']))])
    assert accepts(client_modules, *invalid) == [False] * len(invalid)
    assert accepts(client_modules, plan(), plan(ROW, validation=dict(VALIDATION, valid=False, error_count=1))) == [True, True]


def test_restoration_id_is_assigned_on_save_and_missing_lineage_can_still_be_held(client_modules):
    restored = dict(ROW, shift_id=None, action='reopen')
    held = dict(restored, action='review', reasons=['SERIES_LINEAGE_UNKNOWN'])
    old = dict(held, shift_id='old', reasons=['SERIES_CHANGED'])
    unknown = dict(held, shift_id='unknown', series_id=None, occurrence_on=None)
    assert accepts(client_modules, plan(restored, unknown), plan(old, held), plan(held, restored),
                   plan(restored, ROW), plan(ROW, restored), plan(dict(ROW, shift_id=None))) == [
                       True, True, False, False, False, False]
    results = [{**p['counts'], 'opening_impact': p['opening_impact']} for p in [
        plan(restored, unknown), plan(dict(restored, shift_id='new'), unknown), plan(held), plan(ROW, held)]]
    assert run(client_modules, 'opening_checks.js', 'input.results.map(r=>m.validOpeningResult(r,input.opening))',
               dict(results=results, opening=OPENING)) == [False, True, False, False]
