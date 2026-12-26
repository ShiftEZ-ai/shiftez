"""A merge follows a private-draft copy chain back to its first copy."""

from copy import deepcopy

from apps.api.services.workspace_merge import copy_omitted_people, first_copy_content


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
