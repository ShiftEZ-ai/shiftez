"""A merge follows a private-draft copy chain back to its first copy."""

from copy import deepcopy

from apps.api.services.workspace_merge import copy_omitted_people, first_copy_content, reasoned_blockers
from packages.domain.workspace_merge import plan


def test_final_copy_sessions_are_renamed_to_the_first_copy_ids():
    source = {'workspace': {'rule_adjustments': []}, 'shifts': [
        {'id': 'final-a', 'participants': []}, {'id': 'new-in-final', 'participants': []}]}
    # Each map is from a copy to its immediate parent. The list is newest to oldest.
    chain = [
        type('Fork', (), {'session_map': {'final-a': 'middle-a'}})(),
        type('Fork', (), {'session_map': {'middle-a': 'first-a'}})(),
    ]

    result = first_copy_content(deepcopy(source), chain)

    assert [row['id'] for row in result['shifts']] == ['first-a', 'new-in-final']
    assert source['shifts'][0]['id'] == 'final-a'


def test_a_copy_without_people_cannot_be_merged_through_a_chain():
    fork = type('Fork', (), {
        'session_map': {'copied-a': 'rota-a'},
        'base_content': {'shifts': [{'id': 'rota-a', 'participants': [{'person_id': 'p'}]}]},
        'fork_content': {'shifts': [{'id': 'copied-a', 'participants': []}]},
    })()

    assert copy_omitted_people(fork)


def test_reasoned_rule_blocker_uses_all_sessions_it_covers():
    rows = [{'shift_id': 'new', 'person_id': 'p', 'override_reason': 'Agreed',
             'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00'}]
    findings = [
        {'code': 'MAX_DUTIES', 'person_id': 'p', 'shift_id': 'old',
         'detail': {'override_applied': True, 'affected_shift_ids': ['old', 'new']}},
        {'code': 'MAX_HOURS', 'person_id': 'p', 'shift_id': 'old',
         'start': '2026-10-01T00:00:00+00:00', 'end': '2026-10-08T00:00:00+00:00',
         'detail': {'override_applied': True}},
        {'code': 'TRAVEL_BUFFER', 'person_id': 'p', 'shift_id': 'old',
         'detail': {'override_applied': True, 'previous_shift_id': 'new', 'next_shift_id': 'later'}},
    ]

    assert reasoned_blockers(findings, rows) == [
        {'code': 'MAX_DUTIES', 'person_id': 'p', 'shift_id': 'old'},
        {'code': 'MAX_HOURS', 'person_id': 'p', 'shift_id': 'old'},
        {'code': 'TRAVEL_BUFFER', 'person_id': 'p', 'shift_id': 'old'}]


def test_peopleless_copy_uses_rota_content_as_three_way_assignment_base():
    participant = {'person_id': '00000000-0000-0000-0000-000000000001', 'start': '2026-10-04T08:00:00+00:00',
                   'end': '2026-10-04T12:00:00+00:00', 'segments': []}
    session = {'id': 's', 'start': participant['start'], 'end': participant['end'],
               'participants': [participant]}
    empty_workspace = {'workspace': {}}
    bundles = plan('source', {**empty_workspace, 'shifts': [session]},
                   {**empty_workspace, 'shifts': [{**session, 'participants': []}]},
                   {**empty_workspace, 'shifts': [session]},
                   {**empty_workspace, 'shifts': [{**session, 'participants': []}]}, {'s': 's'},
                   assignment_allowed=lambda *_: True,
                   adjustment_allowed=lambda *_: True,
                   organisation={'timezone': 'UTC'})

    assert [bundle['kind'] for bundle in bundles] == ['both_changed']


def test_peopleless_copy_keeps_omitted_rota_person_contested_when_draft_changes_role():
    person = '00000000-0000-0000-0000-000000000001'
    staff = '00000000-0000-0000-0000-000000000002'
    def row(pid, **extra):
        return {'person_id': pid, 'start': '2026-10-04T08:00:00+00:00',
                'end': '2026-10-04T12:00:00+00:00', 'segments': [], **extra}
    base = {'id': 's', 'start': '2026-10-04T08:00:00+00:00', 'end': '2026-10-04T12:00:00+00:00',
            'participants': [row(person, supervisor_person_id=staff), row(staff)]}
    draft = {**base, 'participants': [row(person, team_lead=True), row(staff)]}
    empty = {'workspace': {}}
    bundles = plan('source', {**empty, 'shifts': [base]}, {**empty, 'shifts': [{**base, 'participants': []}]},
                   {**empty, 'shifts': [draft]}, {**empty, 'shifts': [base]}, {'s': 's'},
                   assignment_allowed=lambda *_: True, adjustment_allowed=lambda *_: True,
                   organisation={'timezone': 'UTC'})

    assert [bundle['kind'] for bundle in bundles] == ['both_changed']


def test_peopleless_copy_does_not_bundle_untouched_rota_people():
    person = '00000000-0000-0000-0000-000000000001'
    added = '00000000-0000-0000-0000-000000000002'
    def row(pid):
        return {'person_id': pid, 'start': '2026-10-04T08:00:00+00:00',
                'end': '2026-10-04T12:00:00+00:00', 'segments': []}
    base = {'id': 's', 'start': '2026-10-04T08:00:00+00:00', 'end': '2026-10-04T12:00:00+00:00',
            'participants': [row(person)]}
    empty = {'workspace': {}}
    bundles = plan('source', {**empty, 'shifts': [base]}, {**empty, 'shifts': [{**base, 'participants': []}]},
                   {**empty, 'shifts': [{**base, 'participants': [row(person), row(added)]}]},
                   {**empty, 'shifts': [base]}, {'s': 's'},
                   assignment_allowed=lambda *_: True, adjustment_allowed=lambda *_: True,
                   organisation={'timezone': 'UTC'})

    assert len(bundles) == 1 and bundles[0]['person_id'] == added
