"""Leave is cleaned on every object of an answer, whatever plain values lie between."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.serialization import fast_json_bytes
from apps.api.services import leave_disclosure
from apps.api.services.series_conflicts import finding_actions
from packages.domain.time import aware


def test_leave_is_cleaned_at_any_depth_and_never_in_opaque_fields():
    leave = {'type': 'Annual leave', 'starts_on': '2026-10-01', 'ends_on': '2026-10-02', 'note': 'private'}
    def body():
        return {'findings': [[{'code': 'UNAVAILABLE', 'leave': dict(leave), 'detail': {'leave': dict(leave), 'n': 1}}], 'text'],
                'score': {'code': 'UNAVAILABLE', 'leave': dict(leave)}, 'other': {'leave': dict(leave)}}
    shown = {key: value for key, value in leave.items() if key != 'note'}
    source = body()
    cleaned = leave_disclosure.sanitize_leave_details(source, 'type', True, opaque_fields=('score',))
    assert cleaned is source
    assert cleaned == {'findings': [[{'code': 'UNAVAILABLE', 'leave': shown, 'detail': {'leave': shown, 'n': 1}}], 'text'],
                       'score': {'code': 'UNAVAILABLE', 'leave': leave}, 'other': {'leave': leave}}
    hidden = leave_disclosure.sanitize_leave_details(body(), 'none', False)
    assert 'leave' not in hidden['findings'][0][0] and 'leave' not in hidden['findings'][0][0]['detail'] and 'leave' not in hidden['score']


WHEN = {'start': '2026-10-01T08:00:00Z', 'end': '2026-10-01T12:00:00Z'}
SHOWN = {'type': 'Annual leave', 'starts_on': '2026-10-01', 'ends_on': '2026-10-01'}
DETAILS = {**SHOWN, 'note': 'Synthetic note'}


def reader(role='coordinator', *, support=None):
    return Actor('id', 'department', 'organisation', 'Reader', frozenset({role}), 'p', 'session',
                 support_grant_id=support)


class LeaveRows:
    """In-memory rows for the real batched lookup and selection."""
    def __init__(self, mode='details'):
        self.info = {}
        self.mode = mode

    def get(self, model, ident):
        if model is m.Department:
            return SimpleNamespace(leave_reason_display=self.mode)
        assert model is m.Organisation
        return SimpleNamespace(timezone='UTC')

    def scalars(self, statement):
        model = statement.column_descriptions[0]['entity']
        if model is m.AvailabilityPattern:
            return []
        assert model is m.Availability
        return [SimpleNamespace(id='a', person_id='p', kind='recorded_leave', request_id=None,
                                start=aware(WHEN['start']), end=aware(WHEN['end']), leave_type_id='annual',
                                leave_type=SHOWN['type'], private_reason=DETAILS['note'])]

    def execute(self, statement):
        assert statement.column_descriptions[0]['entity'] is m.LeaveType
        return SimpleNamespace(all=lambda: [('annual', SHOWN['type'])])


def test_disclosure_never_writes_into_a_shared_schedule_finding_or_a_previous_answer():
    finding = {'code': 'UNAVAILABLE', 'person_id': 'p', **WHEN}
    stored = {'findings': [finding, {'code': 'COVERAGE_GAP'}]}
    before = deepcopy(stored)
    answers = []
    for actor, mode, shown in [
        (reader(), 'details', DETAILS), (reader('auditor'), 'type', SHOWN),
        (reader(), 'none', None), (reader('auditor', support='grant'), 'details', None),
        (reader('programme_lead'), 'details', SHOWN), (reader('staff'), 'details', None),
    ]:
        db = LeaveRows(mode)
        projected = finding_actions(db, actor, stored)
        answer = leave_disclosure.disclose_leave(db, actor, projected)
        expected = deepcopy(before)
        if shown:
            expected['findings'][0]['leave'] = shown
        assert fast_json_bytes(answer) == fast_json_bytes(expected)
        assert stored == projected == before
        answers.append(answer)
    assert answers[0]['findings'][0]['leave'] == DETAILS
    assert answers[0]['findings'][1] is stored['findings'][1]


@pytest.mark.parametrize('own_only', [True, False])
def test_shared_findings_inherit_each_parents_person_independently(own_only):
    shared = [{'code': 'UNAVAILABLE'}]
    rows = [{'person_id': person, 'findings': shared} for person in ('p', 'other')]
    body = {**WHEN, 'rows': rows, 'score': shared}
    before = deepcopy(body)
    result = leave_disclosure.disclose_leave(LeaveRows(), reader(), body, own_only=own_only, opaque_fields=('score',))
    assert result['rows'][0]['findings'] == [{'code': 'UNAVAILABLE', 'leave': SHOWN if own_only else DETAILS}]
    assert result['rows'][1]['findings'] == [{'code': 'UNAVAILABLE'}]
    assert result['score'] is shared and body == before


def test_lookup_stops_at_a_clash_but_sanitizing_continues_through_detail_lists():
    stale = {'type': 'Stored', 'note': 'Old note', 'extra': 'Private'}
    child = {'code': 'UNAVAILABLE', 'leave': stale}
    finding = {'code': 'UNAVAILABLE', **WHEN, 'person_id': 'p', 'other_shift_id': 's',
               'detail': [[{'leave': stale, 'nested': child}]]}
    before = deepcopy(finding)
    result = leave_disclosure.disclose_leave(LeaveRows('type'), reader(), finding)
    assert result['leave'] == SHOWN
    assert result['detail'] == [[{'leave': {'type': 'Stored'},
                                  'nested': {'code': 'UNAVAILABLE', 'leave': {'type': 'Stored'}}}]]
    assert finding == before


@pytest.mark.parametrize('mode,role,shown', [
    ('details', 'coordinator', True), ('none', 'approver', False), ('type', 'staff', False),
])
def test_category_only_strips_evidence_even_if_no_label_can_be_shown(mode, role, shown):
    items = [{'code': 'UNAVAILABLE', '_availability_ids': ids} for ids in (['a'], ['a', 'unknown'], [])]
    body = {**WHEN, 'person_id': 'p', 'items': items, '_availability_ids': ['a']}
    before = deepcopy(body)
    result = leave_disclosure.disclose_leave(LeaveRows(mode), reader(role), body, category_only=True)
    expected = [{'code': 'UNAVAILABLE'} for _ in items]
    if shown:
        expected[0]['leave'] = {'type': 'Annual leave'}
    assert result == {**WHEN, 'person_id': 'p', 'items': expected}
    assert body == before


@pytest.mark.parametrize('own_only', [True, False])
def test_nested_overlap_labels_enrich_the_projected_flags_in_place(own_only):
    flag = {'code': 'UNAVAILABLE', 'availability_id': 'a', **WHEN, 'person_id': 'p'}
    source = {'code': 'TIME_OVERLAP', 'availability_id': 'a', 'detail': {'overlap': [flag]}}
    expected = deepcopy(source)
    result = leave_disclosure.overlap_labels(LeaveRows(), reader(), source, own_only=own_only)
    assert source == expected
    expected_flag = expected['detail']['overlap'][0]
    expected_flag['label'] = 'Annual leave' if own_only else 'Annual leave: Synthetic note'
    if not own_only:
        expected_flag['leave'] = DETAILS
    assert result == expected


def test_disclosure_visits_each_visible_mapping_once_and_reuses_unchanged_branches():
    class Counted(dict):
        visits = 0

        def items(self):
            self.visits += 1
            return super().items()

    rows = [Counted(code='COVERAGE_GAP', detail=Counted(required=1)) for _ in range(20)]
    body = Counted(findings=rows, score=Counted(total=1))
    assert leave_disclosure.disclose_leave(LeaveRows(), reader(), body, opaque_fields=('score',)) is body
    assert body.visits == 1 and body['score'].visits == 0
    assert all(row.visits == row['detail'].visits == 1 for row in rows)
