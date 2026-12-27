"""A colleague's edit on a week that is held alone: what the page asks for, and what it then holds. The compiled module in
Node (logic only, no DOM)."""
import json
import subprocess

import pytest


def run(client_modules, call, *args):
    script = (f"const m=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
              f"console.log(JSON.stringify(m.{call}(...JSON.parse(process.argv[1]))??null));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(args)], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def session(ident, day, **more):
    return {'id': ident, 'start': f'2026-10-0{day}T08:00:00+02:00', 'participants': [], **more}


def finding(key, *shifts, **more):
    return {'key': key, **({'shift_id': shifts[0]} if shifts else {}), **({'detail': {'affected_shift_ids': [*shifts[1:]]}} if shifts[1:] else {}), **more}


def week(revision=4, **workspace):
    return {'partial': True, 'current_input_revision': 1, 'current_availability_revision': 1, 'wishes': [],
            'workspace': {'id': 'w', 'status': 'draft', 'revision': revision, **workspace, 'validation': {'evaluated_at': 'noon', 'fingerprint': 'four',
                'findings': [finding('a', 'a'), finding('b', 'b'), finding('b-with-a', 'b', 'a'), finding('of-nobody'), finding('c', 'c')],
                'coverage': [{'shift_id': ident} for ident in 'abc']}},
            'shifts': [session('a', 4), session('b', 5), session('c', 6, double_booking_conflicts=[{'other_shift_id': 'a'}])]}


EDIT = {'base_revision': 4, 'revision': 5, 'base_check': 'noon/four', 'check': 'one/five', 'shift_ids': ['a']}


def answer(**changed):
    outline = {'current_input_revision': 1, 'current_availability_revision': 1, 'health': {'checked': True},
               'workspace': {'id': 'w', 'status': 'draft', 'revision': 5, 'name': 'New name', 'validation': {'valid': True, 'evaluated_at': 'one', 'fingerprint': 'five'}}}
    return {'part': 'edit', 'revision': 5, 'has_more': False, 'shift_ids': ['a', 'c'], 'items': [session('a', 7)], 'coverage': [{'shift_id': 'a', 'new': True}],
            'findings': [finding('a', 'a', new=True), finding('of-nobody', new=True)], 'wishes': [], 'detail': outline, **changed}


def test_the_sessions_named_are_replaced_and_the_rest_stays(client_modules):
    held = run(client_modules, 'applyEditedPart', week(), EDIT, answer())
    assert [row['id'] for row in held['shifts']] == ['b', 'a']  # in the order of their new times; c is gone
    assert held['partial'] and held['workspace']['name'] == 'New name' and held['health'] == {'checked': True}
    check = held['workspace']['validation']
    assert check['valid'] is True
    assert [(row['key'], row.get('new', False)) for row in check['findings']] == [('b', False), ('a', True), ('of-nobody', True)]
    assert check['coverage'] == [{'shift_id': 'b'}, {'shift_id': 'a', 'new': True}]


@pytest.mark.parametrize('changed', [
    {'revision': 6}, {'has_more': True}, {'detail': None}, {'part': 'shifts'}, {'findings': None},
    {'detail': {**answer()['detail'], 'current_input_revision': 2}},
    {'detail': {**answer()['detail'], 'workspace': {**answer()['detail']['workspace'], 'status': 'submitted'}}}])
def test_an_answer_to_something_else_is_not_put_in(client_modules, changed):
    assert run(client_modules, 'applyEditedPart', week(), EDIT, answer(**changed)) is None


@pytest.mark.parametrize('check', [{'evaluated_at': 'two', 'fingerprint': 'five'}, {'evaluated_at': 'one', 'fingerprint': 'six'}, None])
def test_a_check_that_ended_since_the_edit_is_never_mixed_with_the_old_one(client_modules, check):
    """The findings that would stay are the older check's, and the outline would call them the newer one's."""
    outline = answer()['detail']
    outline['workspace']['validation'] = check
    assert run(client_modules, 'applyEditedPart', week(), EDIT, answer(detail=outline)) is None


def test_a_check_that_ended_between_the_week_and_the_edit_asks_for_nothing(client_modules):
    """What that check changed is not among what the edit names."""
    for other in ('two/four', 'noon/five'):
        assert run(client_modules, 'editedSessions', week(), {**EDIT, 'base_check': other}) is None
    never = week()
    never['workspace']['validation'] = None
    assert run(client_modules, 'editedSessions', never, EDIT) is None
    assert run(client_modules, 'editedSessions', never, {**EDIT, 'base_check': '/'}) == ['a', 'c']


def test_a_session_shown_as_overlapping_a_named_one_is_asked_for_too(client_modules):
    assert run(client_modules, 'editedSessions', week(), EDIT) == ['a', 'c']


@pytest.mark.parametrize('held', [week(3), week(5), week(status='submitted'), week(base_publication_id='p'), {**week(), 'partial': False}, None])
def test_a_week_the_edit_was_not_made_on_asks_for_nothing(client_modules, held):
    assert run(client_modules, 'editedSessions', held, EDIT) is None


def test_two_edits_are_one_only_when_the_second_follows_the_first(client_modules):
    then = {'base_revision': 5, 'revision': 6, 'base_check': 'one/five', 'check': 'two/six', 'shift_ids': ['a', 'b']}
    assert run(client_modules, 'joinedEdit', EDIT, then) == {'base_revision': 4, 'revision': 6, 'base_check': 'noon/four', 'check': 'two/six', 'shift_ids': ['a', 'b']}
    assert run(client_modules, 'joinedEdit', EDIT, {**then, 'base_revision': 6}) is None
    assert run(client_modules, 'joinedEdit', EDIT, {**then, 'base_check': 'later/five'}) is None
    assert run(client_modules, 'joinedEdit', None, then) is None
    assert run(client_modules, 'joinedEdit', EDIT, {**then, 'shift_ids': [str(n) for n in range(50)]}) is None
