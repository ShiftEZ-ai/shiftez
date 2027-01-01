"""rule_changes.ts, the lines a publisher reads (real compiled module in Node): changed, not in the check, nothing, not known."""
import json
import subprocess

import pytest

from packages.contracts.schemas import RULES_NOT_KNOWN

AFFECTS = 'A change may not affect this rota.'
NOT_KNOWN = f'{RULES_NOT_KNOWN} They can’t be compared with today’s rules.'
TAKE_IN = 'reopen the rota and take in the department changes.'


def rules(*names):
    return [{'id': name, 'revision': 1, 'name': name, 'change': 'added'} for name in names]


def lines(client_modules, found, status='approved', reopens=True):
    script = f"""const {{ruleChangeLines}} = await import({json.dumps((client_modules / 'rule_changes.js').as_uri())});
console.log(JSON.stringify(ruleChangeLines({json.dumps(found)}, {json.dumps(status)}, {{reopens: {json.dumps(reopens)}}})));"""
    reply = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert reply.returncode == 0, reply.stderr
    return json.loads(reply.stdout)


@pytest.mark.parametrize('state,changed,not_checked,said', [
    ('same', [], [], []),
    ('unknown', [], [], [NOT_KNOWN]),
    ('unknown', ['A'], [], [f'Rules changed since this rota was approved: A. {AFFECTS}', NOT_KNOWN]),
    ('changed', ['A', 'B', 'C', 'D', 'E'], [], [f'Rules changed since this rota was approved: A, B, C and 2 more. {AFFECTS}']),
    ('changed', [], ['A'], [f'Not in this rota’s check: A. To include it, {TAKE_IN}']),
    ('changed', ['A'], ['B', 'C'], [f'Rules changed since this rota was approved: A. {AFFECTS}',
                                    f'Not in this rota’s check: B, C. To include them, {TAKE_IN}'])])
def test_each_state_has_its_own_lines_and_never_more_than_two(client_modules, state, changed, not_checked, said):
    assert lines(client_modules, {'state': state, 'changed': rules(*changed), 'not_checked': rules(*not_checked)}) == said


def test_nothing_is_said_where_the_comparison_is_not_for_the_reader(client_modules):
    assert lines(client_modules, None) == []


def test_a_submitted_rota_and_a_reader_who_cannot_reopen_have_their_own_words(client_modules):
    found = {'state': 'changed', 'changed': rules('A'), 'not_checked': rules('B')}
    assert lines(client_modules, found, 'submitted', reopens=False) == [
        f'Rules changed since this rota was submitted: A. {AFFECTS}',
        f'Not in this rota’s check: B. To include it, ask a coordinator to {TAKE_IN}']
