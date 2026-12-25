"""#4622: a recurring session whose own set-up cannot be written never holds back the others chosen with it.

It is left out and named with the reason, in the preview, the save and a new rota. One press adds once; Undo takes
back exactly what was added."""
import uuid

import pytest

from .test_series_reconciliation import REASON, template

NO_CLINIC = {'definition': {'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04', 'service_ids': [],
                            'days': [{'weekday': 3, 'start_time': '08:00', 'end_time': '12:00'}]}}


def left_out(series):
    return {'series_id': series['id'], 'name': series['name'], 'code': 'SERVICE_REQUIRED',
            'message': 'Choose a clinic for this staffed duty'}


def expand(h, w, *series, **options):
    return h.command('coordinator', 'series.expand', {'workspace_id': w['id'], 'series_ids': [r['id'] for r in series]},
                     revision=w['revision'], **options)


@pytest.mark.parametrize('faulty_first', [False, True])
def test_the_others_are_added_and_undo_takes_back_exactly_those(h, faulty_first):
    good, faulty = template(h, days=(0, 2)), template(h, **NO_CLINIC)
    w = h.shift(h.workspace())['workspace']
    before = h.detail(w)['shifts']
    chosen = (faulty, good) if faulty_first else (good, faulty)
    shown = h.client('coordinator').post('/api/planner/preview', json={'kind': 'series.expand',
        'expected_revision': w['revision'], 'payload': {'workspace_id': w['id'], 'series_ids': [r['id'] for r in chosen]}})
    assert shown.status_code == 200, shown.text
    assert (shown.json()['counts']['created_count'], shown.json()['left_out']) == (2, [left_out(faulty)])
    assert h.detail(w)['shifts'] == before

    saved = expand(h, w, *chosen)
    assert (saved['created_count'], saved['left_out']) == (2, [left_out(faulty)])
    added = [r for r in h.detail(w)['shifts'] if r not in before]
    assert [r['series_id'] for r in added] == [good['id']] * 2

    # Pressed again with the same choice: nothing is added twice, and what is still missing is named.
    again = expand(h, saved['workspace'], *chosen, status=422)['error']
    assert (again['code'], again['details']) == ('SERVICE_REQUIRED', {'left_out': [left_out(faulty)]})
    assert faulty['name'] in again['message'] and len(h.detail(w)['shifts']) == len(before) + 2

    h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], saved['workspace']['revision'])
    assert h.detail(w)['shifts'] == before


def test_the_same_request_sent_twice_adds_once(h):
    good, faulty = template(h, days=(0,)), template(h, **NO_CLINIC)
    w, key = h.workspace(), str(uuid.uuid4())
    body = {'kind': 'series.expand', 'expected_revision': w['revision'],
            'payload': {'workspace_id': w['id'], 'series_ids': [good['id'], faulty['id']]}}
    first, second = (h.client('coordinator').post('/api/commands', headers={'idempotency-key': key}, json=body) for _ in range(2))
    assert first.status_code == 200, first.text
    assert second.json() == first.json() and len(h.detail(w)['shifts']) == 1


def test_a_new_rota_starts_with_the_others(h):
    good, faulty = template(h, days=(0, 2)), template(h, **NO_CLINIC)
    dates = {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    made = h.command('coordinator', 'workspace.create', {'name': 'Started from recurring sessions', **dates,
                                                         'series_ids': [faulty['id'], good['id']]})
    assert (made['setup']['created'], made['left_out']) == (2, [left_out(faulty)])
    assert {r['series_id'] for r in h.detail(made['workspace'])['shifts']} == {good['id']}
    refused = h.command('coordinator', 'workspace.create', {'name': 'Nothing to start from', **dates,
                                                            'series_ids': [faulty['id']]}, status=422)['error']
    assert (refused['code'], refused['details']) == ('SERVICE_REQUIRED', {'left_out': [left_out(faulty)]})
    assert faulty['name'] in refused['message']


@pytest.mark.parametrize('purpose', ['group', 'protected'])
def test_a_duty_type_that_needs_no_clinic_is_simply_added(h, purpose):
    typ = h.configure('assignment_types', {'name': 'Duty without a clinic ' + purpose, 'starts_on': '2020-01-01',
        'definition': {'purpose': purpose, 'requirements': [] if purpose == 'protected' else [{'minimum': 1, 'maximum': 1}]}})['record']
    series = template(h, assignment_type_id=typ['id'], **NO_CLINIC)
    saved = expand(h, h.workspace(), series)
    assert (saved['created_count'], saved['left_out']) == (1, [])


@pytest.mark.parametrize('sid', ['unknown', 'inactive'])
def test_a_choice_that_is_not_a_set_up_fault_still_refuses_everything(h, sid):
    """Only what an admin can correct in the recurring session is left out. A choice that is gone or switched off is refused."""
    from .test_resources_calendars import update
    good, other = template(h, days=(0,)), template(h, **NO_CLINIC)
    other = {'id': str(uuid.uuid4())} if sid == 'unknown' else update(h, 'recurring_series', other, active=False)
    w = h.workspace()
    refused = expand(h, w, good, other, status=404 if sid == 'unknown' else 422)['error']
    assert refused['code'] == ('NOT_FOUND' if sid == 'unknown' else 'SERIES_INACTIVE') and not h.detail(w)['shifts']
