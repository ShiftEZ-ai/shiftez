"""One version that takes over older and rota-only rules, beside the waiting version 2 rules of a department that still has
older ones: what each approval retires, what its Undo brings back, who may approve it and which rotas follow it."""
from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.conditions import active_rules
from .governance_support import identity, retire_rule
from .test_rule_family_consolidation import (END, REST, START, WEEK, activate, catalogue_rule, conflicts, consolidate, family,  # noqa: F401
                                             in_force, line, make_private, person, policy_row, rota, statuses)
from .test_waiting_rule_beside_older_rule import findings, number, short_rest, version

CAP = {'kind': 'max_duties', 'maximum': 9, 'window': 'week'}
SPAN = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}


def propose2(h, entry, lines, status=200, role='coordinator', **fields):
    return h.command(role, 'rule.propose', {'catalogue_id': entry, 'catalogue_version': 2, 'expected_policy_id': None,
        'expected_revision': None, 'lines': lines, 'reason': 'Synthetic', **fields}, status=status)


def mixed(h, rota):  # noqa: F811
    """A version 2 cap, a rota-only cap and an older department cap, all in force: (current, rota-only, older)."""
    return (catalogue_rule(h, 'workload_limit', [line(5, **SPAN)], catalogue_version=2),
            h.policy({**CAP, 'maximum': 3}, workspace_id=rota['id']), h.policy({**CAP, 'maximum': 4}))


def combine2(h):
    return consolidate(h, 'workload_limit', conflicts(h, 'workload_limit', 2))['record']


def refs(*rows):
    return [{'id': row['id'], 'revision': row['revision']} for row in rows]


# ---- beside the waiting rules of a department with older rules ----

@pytest.mark.parametrize('older', [{'kind': 'min_rest', 'hours': 8}, CAP], ids=['same_family', 'other_family'])
def test_a_waiting_rule_that_takes_nothing_over_starts_beside_an_older_one(h, older):
    waiting = propose2(h, 'duty_spacing', [number(11)])['record']
    beside = h.policy(older)
    applied = activate(h, waiting)
    assert statuses(h, applied, beside) == ['active', 'active'] and version(h) == 1
    assert applied['id'] in {row[2] for row in findings(h, short_rest(h))}


@pytest.mark.parametrize('undo', [True, False], ids=['undo', 'later_retirement'])
def test_taking_over_retires_exactly_the_named_rules_and_both_ways_back_restore_exactly_those(h, rota, undo):  # noqa: F811
    sources = mixed(h, rota)
    before = [policy_row(h, row['id'])['definition'] for row in sources]
    waiting = combine2(h)
    late = h.policy({'kind': 'min_rest', 'hours': 8})  # another family, approved while it waits
    assert version(h) == 1
    reply = h.command('approver', 'policy.activate', {'reason': 'Independent review'}, waiting['id'], waiting['revision'])
    applied = reply['record']
    assert set(applied['definition']['merged_ids']) == {row['id'] for row in sources}
    assert statuses(h, *sources, late) == ['retired'] * 3 + ['active']
    if undo:
        h.command('approver', **reply['undo'])
    else:
        assert set(retire_rule(h, applied, 'Back to separate rules')['restored_ids']) == {row['id'] for row in sources}
    assert statuses(h, applied, *sources, late) == ['retired'] + ['active'] * 4
    assert [policy_row(h, row['id'])['definition'] for row in sources] == before


@pytest.mark.parametrize('state', ['on', 'off', 'ended', 'future'])
def test_the_department_version_follows_the_older_rules_that_are_left_in_any_state(h, rota, state):  # noqa: F811
    mixed(h, rota)
    left = h.policy({'kind': 'min_rest', 'hours': 8})
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, left['id'])
        row.active = state != 'off'
        if state == 'ended':
            row.starts_on, row.ends_on = date(2020, 1, 1), date(2020, 2, 1)
        if state == 'future':
            row.starts_on = date(2031, 1, 1)
    applied = activate(h, combine2(h))
    assert version(h) == 1  # the rules it took over no longer count; the one left still does
    retire_rule(h, left, 'No longer needed')
    assert version(h) == 2
    retire_rule(h, applied, 'Back to separate rules')
    assert version(h) == 1


@pytest.mark.parametrize('native', [False, True], ids=['convertible', 'not_convertible'])
def test_a_first_version_2_rule_is_told_the_same_true_step_before_and_on_proposing(h, native):
    if native:  # a native rule elsewhere: the department can no longer be converted
        catalogue_rule(h, 'duty_spacing', [number(11)], catalogue_version=2)
    first, second = h.policy(CAP), h.policy({**CAP, 'maximum': 7})
    found = conflicts(h, 'workload_limit', 2)['resolution']
    denied = propose2(h, 'workload_limit', [line(5, **SPAN)], 409, consolidates=refs(first, second))['error']
    assert not found['supported'] and denied['code'] == 'DEPARTMENT_CONVERSION_REQUIRED'
    assert found['reason'] == denied['message'] and 'and 1 more rule are stored in the older form' in found['reason']
    assert ('Move them into the catalogue' in found['reason']) is not native
    assert statuses(h, first, second) == ['active', 'active']


def test_a_source_that_left_is_named_and_not_called_a_change_of_the_original(h, rota):  # noqa: F811
    current, only, older = mixed(h, rota)
    waiting = combine2(h)
    retire_rule(h, only, 'No longer needed')
    error = activate(h, waiting, 409)['error']
    assert error['code'] == 'STALE_REVISION' and error['details'] == {'policy_ids': [only['id']]}
    assert f'“{only["name"]}”' in error['message'] and 'original rule' not in error['message']
    assert statuses(h, current, only, older, waiting) == ['active', 'retired', 'active', 'proposed']


DAMAGE = {'no_settings': {'rule': {'kind': 'max_duties'}}, 'no_kind': {'rule': {}}, 'no_rule': {}, 'a_list': [], 'a_text': 'damaged',
          'wrong_shapes': {'rule': {'kind': 'max_duties', 'maximum': {'a': 1}, 'window': 7}, 'scope': 3, 'overrides': 4}}


@pytest.mark.parametrize('damage', DAMAGE)
def test_a_stored_rule_that_does_not_read_is_named_stays_and_never_stops_the_others(h, rota, damage):  # noqa: F811
    current, only, older = mixed(h, rota)
    broken = h.policy({**CAP, 'maximum': 6})
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Policy, broken['id']).definition = DAMAGE[damage]
    found = conflicts(h, 'workload_limit', 2)
    [seen] = [row for row in found['versions'] if row['policy_id'] == broken['id']]
    assert (seen['reason_code'], seen['name'], seen['source']) == ('unreadable_rule', broken['name'], 'legacy')
    assert found['resolution']['supported']
    assert {row['id'] for row in found['resolution']['consolidates']} == {only['id'], older['id']}
    assert conflicts(h, 'duty_spacing', 2)['versions'] == []  # its kind belongs to another family


# ---- never weaker, and one person where that is allowed ----

@pytest.fixture
def rests(h, rota):  # noqa: F811
    """Three mandatory rests on the same dates: the department's 11 h, one rota's 12 h and an older 13 h."""
    return (catalogue_rule(h, REST, [line(11, 'min')]), h.policy({'kind': 'min_rest', 'hours': 12}, workspace_id=rota['id']),
            h.policy({'kind': 'min_rest', 'hours': 13}))


def test_one_version_of_several_safety_rules_is_as_strict_as_the_strictest_of_them(h, rests):
    current, only, older = rests
    found = conflicts(h, REST)
    assert found['replaces'] and {row['policy']['policy_id'] for row in found['replaces']} == {only['id'], older['id']}
    for row in found['replaces']:  # each with its own number and the one that takes its place
        [change] = row['lines']
        assert change['was']['numbers']['min']['value'] == {only['id']: 12, older['id']: 13}[row['policy']['policy_id']]
        assert [new['numbers']['min']['value'] for new in change['now']] == [13]
    narrower = {
        'the strictest number is lost': ([line(12, 'min')], {older['id']}),
        'only one person keeps it': ([line(11, 'min'), line(13, 'min', who=person(h.seed['people'][0]))], {only['id'], older['id']}),
        'only one place keeps it': ([line(11, 'min'), line(13, 'min', where={'conditions': [
            {'field': 'location_ids', 'values': [h.seed['locations'][0]]}]})], {only['id'], older['id']}),
        'only some dates keep it': ([line(11, 'min'), line(13, 'min', starts_on=START, ends_on=END)], {older['id']}),
    }
    for case, (lines, weakened) in narrower.items():
        denied = consolidate(h, REST, found, 422, lines=lines)['error']
        assert denied['code'] in {'CONSOLIDATION_WEAKENS_SAFETY', 'SOLVER_RULE_INCOMPATIBLE'}, (case, denied)
        if denied['code'] == 'CONSOLIDATION_WEAKENS_SAFETY':
            assert set(denied['details']['policy_ids']) == weakened, case
    waiting = consolidate(h, REST, found)['record']
    # The approver reads the same replaced rules, old and new numbers, before deciding.
    shown = conflicts(h, REST, role='approver')['replaces']
    assert [(row['policy']['policy_id'], [x['now'][0]['numbers']['min']['value'] for x in row['lines']]) for row in shown] == [
        (row['policy']['policy_id'], [13]) for row in found['replaces']]
    applied = activate(h, waiting)
    assert {row[:2] for row in in_force(h, 'min_rest')} == {(applied['id'], 13)}


def planner(h):
    """One person who plans and approves, with the permission to approve their own rules."""
    ident = identity(h, 'single_planner', ['coordinator', 'approver'])
    h.command('admin', 'self_approval.grant', {'identity_id': ident, 'actions': ['rule.activate'], 'starts_on': '2026-10-01',
              'ends_on': '2026-11-01', 'reason': 'Single planner'})
    return 'single_planner'


def test_a_single_planner_combines_safety_rules_alone_when_nothing_is_weaker(h, rota):  # noqa: F811
    current = catalogue_rule(h, REST, [line(11, 'min')])
    only = h.policy({'kind': 'min_rest', 'hours': 12}, workspace_id=rota['id'])
    who = planner(h)
    waiting = consolidate(h, REST, conflicts(h, REST, role=who), role=who)['record']
    assert h.client(who).post(f"/api/policies/{waiting['id']}/review", json={'reason': 'Same person'}).json()['weakens_safety'] is False
    activate(h, waiting, role=who)
    assert statuses(h, current, only) == ['retired', 'retired']


def test_a_single_planner_still_needs_someone_else_without_the_permission(h, family):  # noqa: F811
    identity(h, 'planner_without', ['coordinator', 'approver'])
    waiting = consolidate(h, WEEK, conflicts(h, WEEK), role='planner_without')['record']
    assert activate(h, waiting, 403, role='planner_without')['error']['code'] == 'SELF_APPROVAL'


# ---- all or nothing ----

def test_a_failure_half_way_changes_nothing(h, rota, monkeypatch):  # noqa: F811
    from apps.api.errors import Problem
    from apps.api.services import leadership
    sources, seen = mixed(h, rota), []
    waiting = combine2(h)
    before = [policy_row(h, row['id']) for row in (*sources, waiting)]

    def stop(db, actor, policy):
        seen.extend(db.get(m.Policy, row['id']).status for row in sources)
        raise Problem(409, 'SYNTHETIC_STOP', 'Stopped after the rules were retired')
    monkeypatch.setattr(leadership, 'activate_conversion', stop)
    assert activate(h, waiting, 409)['error']['code'] == 'SYNTHETIC_STOP'
    assert seen == ['retired'] * 3
    assert [policy_row(h, row['id']) for row in (*sources, waiting)] == before


def changed(h, rota, only):  # noqa: F811
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, only['id'])
        row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'maximum': 8}}
        row.revision += 1


def hidden(h, rota, only):  # noqa: F811
    make_private(h, rota)


@pytest.mark.parametrize('change', [changed, hidden])
def test_undo_and_retirement_refuse_when_a_replaced_rule_changed_meanwhile(h, rota, change):  # noqa: F811
    sources = mixed(h, rota)
    waiting = combine2(h)
    reply = h.command('approver', 'policy.activate', {'reason': 'Independent review'}, waiting['id'], waiting['revision'])
    applied, only = reply['record'], sources[1]
    change(h, rota, only)
    before = [policy_row(h, row['id']) for row in (applied, *sources)]
    undone = h.command('approver', **reply['undo'], status=409)['error']
    retired = h.command('approver', 'policy.retire', {'reason': 'Back'}, applied['id'], applied['revision'], status=409)['error']
    for said in (str(undone), retired['message']):
        assert 'come back together or not at all' in said
        assert (only['name'] in said) is (change is changed)  # a private rota's rule is never named
    assert retired['code'] == 'STALE_REVISION'
    assert [policy_row(h, row['id']) for row in (applied, *sources)] == before


# ---- which rotas follow it ----

def test_rotas_in_work_follow_the_one_version_and_published_rotas_keep_theirs(h):
    current = catalogue_rule(h, WEEK, [line(5)])
    rotas = {}
    for week, state in enumerate(('draft', 'submitted', 'approved', 'published')):
        first = date(2026, 10, 4 + 7 * week)
        w = h.workspace(f'Synthetic {state}', str(first), str(date.fromordinal(first.toordinal() + 7)))
        rotas[state] = h.shift(w, f'{first}T08:00:00+02:00', f'{first}T12:00:00+02:00')['workspace']
    only = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, workspace_id=rotas['draft']['id'])
    for state, steps in (('submitted', 1), ('approved', 2), ('published', 3)):
        w = h.detail(rotas[state])['workspace']
        for step, role in (('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator'))[:steps]:
            w = h.lifecycle(w, step, role)['workspace']

    def used(w):
        return {c['id'] for c in active_rules(h.snapshot(h.detail(w)['workspace'])) if c['definition']['rule']['kind'] == 'max_duties'}
    assert used(rotas['draft']) == {current['id'], only['id']}
    assert all(used(rotas[state]) == {current['id']} for state in ('submitted', 'approved', 'published'))
    applied = activate(h, consolidate(h, WEEK, conflicts(h, WEEK))['record'])
    # As after any new version: a draft made earlier also keeps the limit it captured, never the rule that was retired since.
    assert used(rotas['draft']) == {applied['id'], current['id']}
    assert used(rotas['submitted']) == used(rotas['approved']) == {applied['id']}
    assert used(rotas['published']) == {current['id']}
    assert used(h.workspace('Synthetic new rota', START, END)) == {applied['id']}
