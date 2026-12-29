"""Live room and area place-capacity drift at Submit, Approve, Publish and draft notices (#5012)."""
import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain import validation
from tests.test_draft_catalogue_safety import (
    catalogue,
    change_place,
    finding,
    issue_overlapping_duty,
    store,
)


def _capacity_refusal(error, *, resource_id, resource_name, capacity, old_capacity=None):
    assert error['code'] == 'VALIDATION_FAILED', error
    assert error['details'].get('refresh_baseline') is True, error
    assert resource_name in error['message'], error
    assert str(capacity) in error['message'], error
    if old_capacity is not None:
        assert str(old_capacity) in error['message'], error
    matched = [
        row for row in error['details']['findings']
        if row['code'] == 'RESOURCE_CAPACITY'
        and row['severity'] == 'error'
        and (row.get('detail') or {}).get('resource_id') == resource_id
        and (row.get('detail') or {}).get('capacity') == capacity
        and (row.get('detail') or {}).get('current_capacity') is True
        and (old_capacity is None or (row.get('detail') or {}).get('old_capacity') == old_capacity)
    ]
    assert matched, error['details']['findings']
    for row in matched:
        assert resource_name in row['message']
        assert str(capacity) in row['message']
        if old_capacity is not None:
            assert str(old_capacity) in row['message']
    return matched


@pytest.mark.parametrize('gate', ['submit', 'approve', 'publish'])
def test_room_losing_places_refused_at_submit_approve_publish_while_editing_keeps_baseline(store, gate):
    h = store
    room = change_place(h, catalogue(h, 'locations', h.seed['locations'][0]), name='Synthetic North Room', capacity=2)
    draft = h.shift(h.workspace('Room capacity drop'))['workspace']
    draft = h.shift(draft, location=0, people=h.seed['people'][1:2])['workspace']
    # Validate once so cached validation exists before live capacity changes.
    validated = h.lifecycle(draft, 'validate')['workspace']
    assert validated['validation']['valid']

    if gate == 'submit':
        change_place(h, room, capacity=1)
        # Draft editing / validation still keeps the captured baseline limit of 2.
        assert validation.capacity_limit(h.snapshot(validated), room['id']) == 2
        rechecked = h.lifecycle(validated, 'validate')['workspace']
        assert rechecked['validation']['valid']
        refusal = h.lifecycle(rechecked, 'submit', status=422)['error']
        _capacity_refusal(refusal, resource_id=room['id'], resource_name='Synthetic North Room', capacity=1, old_capacity=2)
        assert h.detail(rechecked)['workspace']['status'] == 'draft'
        target = rechecked
    elif gate == 'approve':
        submitted = h.lifecycle(validated, 'submit')['workspace']
        change_place(h, room, capacity=1)
        assert validation.capacity_limit(h.snapshot(submitted), room['id']) == 2
        refusal = h.lifecycle(submitted, 'approve', 'approver', status=422)['error']
        _capacity_refusal(refusal, resource_id=room['id'], resource_name='Synthetic North Room', capacity=1, old_capacity=2)
        assert h.detail(submitted)['workspace']['status'] == 'submitted'
        target = h.lifecycle(submitted, 'reopen')['workspace']
    else:
        submitted = h.lifecycle(validated, 'submit')['workspace']
        approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
        change_place(h, room, capacity=1)
        assert validation.capacity_limit(h.snapshot(approved), room['id']) == 2
        refusal = h.lifecycle(approved, 'publish', status=422)['error']
        assert 'stale_approval' not in refusal['details']
        _capacity_refusal(refusal, resource_id=room['id'], resource_name='Synthetic North Room', capacity=1, old_capacity=2)
        assert h.detail(approved)['workspace']['status'] == 'approved'
        target = h.lifecycle(approved, 'reopen')['workspace']

    # Refresh draft baseline picks up the live limit (1) and surfaces RESOURCE_CAPACITY in draft validation.
    refreshed = h.refresh_draft_baseline(target)
    after_refresh = h.lifecycle(refreshed, 'validate')['workspace']
    assert finding(after_refresh['validation'], 'RESOURCE_CAPACITY', capacity=1, resource_id=room['id'])


@pytest.mark.parametrize('gate', ['submit', 'approve', 'publish'])
def test_shared_parent_area_losing_places_refused_at_submit_approve_publish(store, gate):
    h = store
    area = h.configure('locations', {
        'name': 'Synthetic Outpatient Wing', 'starts_on': '2020-01-01',
        'location_type_id': h.seed['location_type'], 'capacity': 2,
    })['record']
    for ident in h.seed['locations']:
        change_place(h, catalogue(h, 'locations', ident), parent_id=area['id'])
    draft = h.shift(h.workspace('Shared area capacity drop'))['workspace']
    draft = h.shift(draft, location=1, people=h.seed['people'][1:2])['workspace']
    draft = h.lifecycle(draft, 'validate')['workspace']
    assert draft['validation']['valid']

    if gate == 'submit':
        change_place(h, area, capacity=1)
        assert h.lifecycle(draft, 'validate')['workspace']['validation']['valid']
        refusal = h.lifecycle(draft, 'submit', status=422)['error']
    elif gate == 'approve':
        submitted = h.lifecycle(draft, 'submit')['workspace']
        change_place(h, area, capacity=1)
        refusal = h.lifecycle(submitted, 'approve', 'approver', status=422)['error']
    else:
        submitted = h.lifecycle(draft, 'submit')['workspace']
        approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
        change_place(h, area, capacity=1)
        refusal = h.lifecycle(approved, 'publish', status=422)['error']
        assert 'stale_approval' not in refusal['details']

    _capacity_refusal(refusal, resource_id=area['id'], resource_name='Synthetic Outpatient Wing', capacity=1, old_capacity=2)


@pytest.mark.parametrize('gate', ['submit', 'approve', 'publish'])
def test_room_entering_full_parent_area_with_published_session_refused_at_all_gates(store, gate):
    h = store
    area = h.configure('locations', {
        'name': 'Synthetic Full Area', 'starts_on': '2020-01-01',
        'location_type_id': h.seed['location_type'], 'capacity': 1,
    })['record']
    room0 = change_place(h, catalogue(h, 'locations', h.seed['locations'][0]), name='Synthetic Moved Room', capacity=2)
    room1 = change_place(h, catalogue(h, 'locations', h.seed['locations'][1]), parent_id=area['id'])
    issue_overlapping_duty(h, room1['id'])

    draft = h.shift(h.workspace('Room enters full area'))['workspace']
    draft = h.lifecycle(draft, 'validate')['workspace']
    assert draft['validation']['valid']

    if gate == 'submit':
        change_place(h, room0, parent_id=area['id'])
        # Editing / validate still keeps captured baseline without parent area.
        assert h.lifecycle(draft, 'validate')['workspace']['validation']['valid']
        refusal = h.lifecycle(draft, 'submit', status=422)['error']
    elif gate == 'approve':
        submitted = h.lifecycle(draft, 'submit')['workspace']
        change_place(h, room0, parent_id=area['id'])
        refusal = h.lifecycle(submitted, 'approve', 'approver', status=422)['error']
    else:
        submitted = h.lifecycle(draft, 'submit')['workspace']
        approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
        change_place(h, room0, parent_id=area['id'])
        refusal = h.lifecycle(approved, 'publish', status=422)['error']

    matched = _capacity_refusal(refusal, resource_id=area['id'], resource_name='Synthetic Full Area',
                                capacity=1, old_capacity=2)
    assert 'Synthetic Moved Room' in refusal['message']
    assert matched[0]['detail']['published_sessions'] == 1
    assert matched[0]['detail']['scheduled_sessions'] == 2


def test_room_entering_full_grandparent_area_with_draft_sessions_refused_at_submit(store):
    h = store
    wing_a = h.configure('locations', {
        'name': 'Synthetic Wing A', 'starts_on': '2020-01-01',
        'location_type_id': h.seed['location_type'], 'capacity': 2,
    })['record']
    wing_b = h.configure('locations', {
        'name': 'Synthetic Wing B', 'starts_on': '2020-01-01',
        'location_type_id': h.seed['location_type'], 'capacity': 2,
    })['record']
    change_place(h, catalogue(h, 'locations', h.seed['locations'][0]), parent_id=wing_a['id'], capacity=2)
    change_place(h, catalogue(h, 'locations', h.seed['locations'][1]), parent_id=wing_b['id'], capacity=2)

    draft = h.shift(h.workspace('Grandparent hierarchy'))['workspace']
    draft = h.shift(draft, location=1, people=h.seed['people'][1:2])['workspace']
    assert h.lifecycle(draft, 'validate')['workspace']['validation']['valid']

    building = h.configure('locations', {
        'name': 'Synthetic Shared Building', 'starts_on': '2020-01-01',
        'location_type_id': h.seed['location_type'], 'capacity': 1,
    })['record']
    change_place(h, wing_a, parent_id=building['id'])
    change_place(h, wing_b, parent_id=building['id'])

    # Draft validate keeps captured baseline; Submit refuses via live grandparent hierarchy.
    assert h.lifecycle(draft, 'validate')['workspace']['validation']['valid']
    refusal = h.lifecycle(draft, 'submit', status=422)['error']
    _capacity_refusal(refusal, resource_id=building['id'], resource_name='Synthetic Shared Building',
                      capacity=1, old_capacity=2)


def test_more_places_shows_non_blocking_refresh_notice_and_clears_after_refresh(store):
    h = store
    room = change_place(h, catalogue(h, 'locations', h.seed['locations'][0]), name='Synthetic Expanded Room', capacity=1)
    draft = h.shift(h.workspace('More places notice'))['workspace']
    checked_before = h.lifecycle(draft, 'validate')['workspace']
    assert checked_before['validation']['valid']
    assert not [f for f in checked_before['validation']['findings'] if f['code'] == 'PLACE_CAPACITY_INCREASED']

    change_place(h, room, capacity=3)

    # Automatic and manual validate both surface the non-blocking info notice without breaking validity or warning_count.
    for payload in ({'reason': 'Check live capacity notice', 'automatic': True},
                    {'reason': 'Check live capacity notice'}):
        checked = h.command('coordinator', 'workspace.validate', payload,
                            checked_before['id'], checked_before['revision'])
        report = checked['validation']
        assert report['valid'] and report['error_count'] == 0 and report['warning_count'] == 0
        notices = [f for f in report['findings'] if f['code'] == 'PLACE_CAPACITY_INCREASED']
        assert len(notices) == 1, report['findings']
        notice = notices[0]
        assert notice['severity'] == 'info'
        assert 'Synthetic Expanded Room' in notice['message']
        assert '1' in notice['message'] and '3' in notice['message']
        assert 'Refresh draft baseline' in notice['message']
        assert notice['detail'] == {
            'resource_id': room['id'], 'resource_name': 'Synthetic Expanded Room',
            'old_capacity': 1, 'capacity': 3, 'refresh_baseline': True,
        }

    # Without adding a 2nd session, Submit and Approve are NOT blocked by the info notice.
    submitted = h.lifecycle(checked_before, 'submit')['workspace']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    reopened = h.lifecycle(approved, 'reopen')['workspace']

    # Draft still enforces captured ceiling of 1 until Refresh draft baseline.
    second = h.shift(reopened, location=0, people=h.seed['people'][1:2], status=(200, 422))
    if 'workspace' in second:
        current_draft = h.lifecycle(second['workspace'], 'validate')['workspace']
        details = current_draft['validation']
    else:
        current_draft = reopened
        details = second['error']['details']
    assert finding(details, 'RESOURCE_CAPACITY', capacity=1, resource_id=room['id'])

    # Refresh draft baseline clears the notice and allows up to 3 overlapping sessions.
    refreshed = h.refresh_draft_baseline(current_draft)
    after_refresh = h.lifecycle(refreshed, 'validate')['workspace']
    assert not [f for f in after_refresh['validation']['findings'] if f['code'] == 'PLACE_CAPACITY_INCREASED']
    if 'workspace' not in second:
        after_refresh = h.shift(after_refresh, location=0, people=h.seed['people'][1:2])['workspace']
        after_refresh = h.lifecycle(after_refresh, 'validate')['workspace']
    assert after_refresh['validation']['valid']


def test_published_rota_is_unchanged_after_place_capacity_changes(store):
    h = store
    room = change_place(h, catalogue(h, 'locations', h.seed['locations'][0]), name='Synthetic Issued Room', capacity=2)
    draft = h.shift(h.workspace('Published rota stays intact'))['workspace']
    draft = h.shift(draft, location=0, people=h.seed['people'][1:2])['workspace']
    pub = h.publish(draft)
    pub_id = pub['publication_id']
    before = h.get('coordinator', '/api/publications/' + pub_id)['snapshot']
    assert before['place_capacity']['limits'][room['id']] == 2

    # Shrink capacity to 1, then expand to 4: the published snapshot is untouched and operational coverage emits no draft notice.
    room = change_place(h, room, capacity=1)
    assert h.get('coordinator', '/api/publications/' + pub_id)['snapshot'] == before
    coverage_shrunk = h.get('coordinator', '/api/publications/' + pub_id + '/coverage')['evaluation']
    assert not [f for f in coverage_shrunk['findings'] if f['code'] == 'PLACE_CAPACITY_INCREASED']
    assert not [f for f in coverage_shrunk['findings'] if (f.get('detail') or {}).get('current_capacity')]

    change_place(h, room, capacity=4)
    assert h.get('coordinator', '/api/publications/' + pub_id)['snapshot'] == before
    coverage_expanded = h.get('coordinator', '/api/publications/' + pub_id + '/coverage')['evaluation']
    assert not [f for f in coverage_expanded['findings'] if f['code'] == 'PLACE_CAPACITY_INCREASED']


def test_place_capacity_notices_and_refusals_are_isolated_per_organisation(h):
    from apps.api.auth import PASSWORDS
    from tests.conftest import TEST_PASSWORD
    from tests.test_organisation_isolation import second_organisation

    draft = h.shift(h.workspace('Tenant A draft'))['workspace']
    with transaction(h.app.state.engine) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
        other_loc = db.get(m.Location, other['location'])
        other_loc.name = 'Other Tenant Room'
        other_loc.capacity = 10

    checked = h.lifecycle(draft, 'validate')['workspace']
    assert checked['validation']['valid']
    assert not [f for f in checked['validation']['findings'] if f['code'] == 'PLACE_CAPACITY_INCREASED']
    assert 'Other Tenant Room' not in str(checked['validation'])
    submitted = h.lifecycle(checked, 'submit')['workspace']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    published = h.lifecycle(approved, 'publish')
    assert published['publication_id']


def test_place_capacity_increased_issue_keys_are_distinct_per_resource():
    from packages.domain.rota_summary import issue_key

    findings = [
        {'code': 'PLACE_CAPACITY_INCREASED', 'detail': {'resource_id': 'room-a'}},
        {'code': 'PLACE_CAPACITY_INCREASED', 'detail': {'resource_id': 'room-b'}},
    ]
    assert len({issue_key(f) for f in findings}) == 2
