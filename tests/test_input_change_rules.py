from copy import deepcopy

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.input_changes import rules_changed
from apps.api.services import reviews
from packages.domain.conditions import active_rules
from packages.domain.input_manifest import manifest


@pytest.fixture
def rule_snapshot(h):
    rule = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    data = h.snapshot(h.workspace())
    policy = next(row for row in data['policies'] if row['id'] == rule['id'])
    return {**data, 'policies': [policy], '_live_safety_staleness': {'policies': [deepcopy(policy)]}}


def test_rule_label_and_dirty_hint_do_not_change_check_or_review(rule_snapshot):
    before = manifest(rule_snapshot, include_review=True)
    renamed = deepcopy(rule_snapshot)
    renamed['organisation']['input_revision'] += 1
    for row in (renamed['policies'][0], renamed['_live_safety_staleness']['policies'][0]):
        row['name'] = 'New label'
        row['revision'] += 1
    after = manifest(renamed, include_review=True)
    assert before['dirty_hint'] != after['dirty_hint']
    assert before['token'] == after['token']
    assert before['review_token'] == after['review_token']


@pytest.mark.parametrize('change', ['maximum', 'scope', 'starts_on', 'severity', 'active', 'status'])
def test_live_rule_changes_hold_generation_even_with_frozen_rules(rule_snapshot, change):
    before = manifest(deepcopy(rule_snapshot), include_review=True)
    row = rule_snapshot['_live_safety_staleness']['policies'][0]
    if change == 'maximum':
        row['definition']['rule']['maximum'] = 9
    elif change == 'scope':
        row['definition']['scope']['weekdays'] = [1]
    elif change == 'severity':
        row['definition']['severity'] = 'advisory'
    else:
        row[change] = {'starts_on': '2026-10-05', 'active': False, 'status': 'retired'}[change]
    after = manifest(rule_snapshot, include_review=True)
    assert before['token'] != after['token']
    assert before['review_token'] != after['review_token']
    old, new = (value['sources']['live_safety:live_safety']['facts'] for value in (before, after))
    assert rules_changed([{'kind': 'live_safety', 'before': old, 'after': new}])


@pytest.mark.parametrize('live', [False, True])
def test_approved_exception_keeps_its_rule_revision_binding(rule_snapshot, live):
    inputs = rule_snapshot['_live_safety_staleness'] if live else rule_snapshot
    rule, = inputs['policies']
    inputs['exceptions'] = [{'id': 'exception', 'policy_id': rule['id'], 'status': 'approved',
                             'policy_revision': rule['revision']}]
    before = manifest(rule_snapshot, include_review=True)
    rule['revision'] += 1
    after = manifest(rule_snapshot, include_review=True)
    assert before['token'] != after['token']
    assert before['review_token'] != after['review_token']


def test_same_rule_versions_cannot_mask_a_changed_captured_limit(rule_snapshot):
    captured, = rule_snapshot['policies']
    rule_snapshot['policies'].append({**deepcopy(captured), 'revision': captured['revision'] + 1})
    before = manifest(rule_snapshot)
    captured['definition']['rule']['maximum'] = 3
    assert manifest(rule_snapshot)['token'] != before['token']


@pytest.mark.parametrize('change,expected', [
    ('activation', True), ('retirement', True), ('definition', True), ('starts_on', True),
    ('name', False), ('revision', True), ('proposal', False), ('availability', False),
])
def test_live_rule_changes_use_the_audited_scheduling_fields(change, expected):
    policy = {'id': 'rule', 'status': 'active', 'active': True, 'revision': 1,
              'definition': {'rule': {'kind': 'max_duties', 'maximum': 5}}}
    before, after = {'policies': [policy]}, {'policies': [deepcopy(policy)]}
    if change == 'activation':
        before['policies'] = []
    elif change == 'retirement':
        after['policies'][0].update(status='retired', active=False)
    elif change == 'definition':
        after['policies'][0]['definition']['rule']['maximum'] = 6
    elif change == 'starts_on':
        after['policies'][0]['starts_on'] = '2026-11-01'
    elif change == 'proposal':
        after['policies'].append({**policy, 'id': 'proposal', 'status': 'proposed'})
    elif change == 'availability':
        after['availability'] = [{'id': 'leave'}]
    else:
        after['policies'][0][change] = 2
    assert rules_changed([{'kind': 'live_safety', 'before': before, 'after': after}]) is expected


def test_generated_person_lines_do_not_count_as_governed_policy_changes():
    # The resolver labels generated protected-time lines as policy sources too.
    assert not rules_changed([{'kind': 'rule_lines', 'source_kind': 'policies'}])
    assert not rules_changed([{'kind': 'policies', 'source_kind': 'event_occurrences'}])


@pytest.mark.parametrize('live', [False, True])
@pytest.mark.parametrize('second_level', ['mandatory', 'medium'])
def test_catalogue_versions_keep_their_own_selectors_and_review_membership(h, second_level, live):
    from .test_rule_lines import holds
    from .test_rule_lines_inherit import made, n, person

    data = h.snapshot(h.workspace())
    first, second = h.seed['people'][:2]
    old = made('duties_per_week', [
        {'numbers': {'max': n(1)}},
        {'who': person(first), 'numbers': {'max': n(None, None)}},
    ])
    old['department_id'] = data['workspace']['department_id']
    new = {**deepcopy(old), 'revision': 2}
    new['definition']['rule']['lines'][0]['numbers']['max'] = n(4, second_level)

    captured = deepcopy([old, new])

    def fingerprints():
        results = []
        for rows in ([old, new], [new, old]):
            snapshot = {**data, 'policies': captured if live else rows}
            if live:
                snapshot['_live_safety_staleness'] = {'policies': rows}
            original = deepcopy(snapshot)
            result = manifest(snapshot, include_review=True)
            assert len([k for k in result['sources'] if k.startswith('rule_lines:')]) == 4
            copies = active_rules(rows, context=snapshot)
            assert len(copies) == 2
            for source, copy in zip(rows, copies, strict=True):
                excluded, = source['definition']['rule']['lines'][1]['who']['conditions'][0]['values']
                for pool in (rows, copies):
                    for pid in (first, second):
                        assert holds({**snapshot, 'policies': pool}, copy, pid, '2026-10-05') == (pid != excluded)
            assert snapshot == original
            results.append((result['token'], result['review_token']))
        assert results[0] == results[1]
        return results[0]

    before = fingerprints()
    old['definition']['rule']['lines'][1]['who'] = person(second)
    changed = fingerprints()
    assert changed[0] != before[0] and changed[1] != before[1]
    new['definition']['rule']['lines'][1]['who'] = person(second)
    after = fingerprints()
    assert after[0] != changed[0]
    assert (after[1] != changed[1]) is (second_level == 'mandatory')


@pytest.mark.parametrize('submitted', [False, True])
def test_safety_label_edit_preserves_the_captured_obligation_and_submission(h, submitted):
    rule = ({'kind': 'forbidden_transition', 'from_type_ids': [h.seed['type']], 'to_type_ids': [h.seed['type']]}
            if submitted else {'kind': 'restriction', 'weekdays': [2]})
    policy = h.policy(rule)
    w = h.shift(h.workspace())['workspace']
    if submitted:
        w = h.lifecycle(w, 'submit')['workspace']
    before = h.snapshot(w)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, policy['id'])
        row.name = 'Updated label'
        row.revision += 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    after = h.snapshot(w)
    for data in (before, after):
        copies = [p for p in active_rules(data) if p['definition']['rule']['kind'] == rule['kind']]
        assert len(copies) == 1
    assert before['fingerprint'] == after['fingerprint']
    # Draft snapshots only include the full fingerprint by default.
    def review_token(snapshot):
        evidence = snapshot['input_manifest'] if submitted else manifest(snapshot, include_review=True)
        return evidence['review_token']

    assert review_token(before) == review_token(after)
    assert before['input_manifest']['dirty_hint'] != after['input_manifest']['dirty_hint']
    if submitted:
        with transaction(h.app.state.engine) as db:
            assert reviews.inputs_match(db.get(m.Workspace, w['id']), after)
        listed = h.get('approver', '/api/workspaces?limit=50&offset=0')['workspaces']
        assert not next(r for r in listed if r['id'] == w['id'])['outdated']
        assert h.lifecycle(w, 'approve', 'approver')['workspace']['status'] == 'approved'
    else:
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, policy['id'])
            row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'weekdays': [3]}}
            row.revision += 1
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        changed = h.snapshot(w)
        assert changed['fingerprint'] != after['fingerprint']
        assert review_token(changed) != review_token(after)
        assert sorted(p['definition']['rule']['weekdays'] for p in active_rules(changed)
                      if p['definition']['rule']['kind'] == 'restriction') == [[2], [3]]


@pytest.mark.parametrize('kind', ['diverged', 'personal_zero'])
def test_rename_keeps_distinct_obligations_current_through_submission(h, kind):
    from .test_rule_catalogue_api import approve, line, person, propose
    from .test_rule_lines_inherit import n

    if kind == 'diverged':
        policy = h.policy({'kind': 'restriction', 'weekdays': [2]})
    else:
        lines = [line(numbers={'max': n(4)}), line(who=person(h.seed['people'][1]), numbers={'max': n(0)})]
        policy = approve(h, propose(h, 'duties_per_week', lines)['record'])
    w = h.shift(h.workspace())['workspace']

    def edit(*, label=None, limit=None):
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, policy['id'])
            if label:
                row.name = label
            else:
                definition = deepcopy(row.definition)
                if kind == 'diverged':
                    definition['rule']['weekdays'] = [limit]
                else:
                    definition['rule']['lines'][0]['numbers']['max']['value'] = limit
                row.definition = definition
            row.revision += 1
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    def obligations(snapshot):
        return sorted((r['definition']['rule'].get('weekdays', [None])[0] if kind == 'diverged'
                       else r['definition']['rule']['maximum'], r['id'])
                      for r in active_rules(snapshot) if r.get('_source_policy_id', r['id']) == policy['id'])

    if kind == 'diverged':
        edit(limit=3)
    for stage in ('draft', 'submitted'):
        if stage == 'submitted':
            w = h.lifecycle(w, 'submit')['workspace']
        before = h.snapshot(w)
        edit(label='New label ' + stage)
        after = h.snapshot(w)
        assert obligations(before) == obligations(after)
        assert [value for value, _ in obligations(after)] == ([2, 3] if kind == 'diverged' else [0, 4])
        assert len({ident for _, ident in obligations(after)}) == 2
        assert before['fingerprint'] == after['fingerprint']
        assert before['input_manifest']['dirty_hint'] != after['input_manifest']['dirty_hint']
        assert manifest(before, include_review=True)['review_token'] == manifest(after, include_review=True)['review_token']
    with transaction(h.app.state.engine) as db:
        assert reviews.inputs_match(db.get(m.Workspace, w['id']), after)
    edit(limit=4 if kind == 'diverged' else 2)
    changed = h.snapshot(w)
    assert [value for value, _ in obligations(changed)] == ([2, 4] if kind == 'diverged' else [0, 2])
    assert changed['fingerprint'] != after['fingerprint']
    assert changed['input_manifest']['review_token'] != after['input_manifest']['review_token']
    with transaction(h.app.state.engine) as db:
        assert not reviews.inputs_match(db.get(m.Workspace, w['id']), changed)


@pytest.mark.parametrize('live', [False, True])
def test_review_tracks_inherited_strength_selectors_but_not_independent_targets(h, live):
    from .test_rule_lines_inherit import made, n, person

    data = h.snapshot(h.workspace())
    subject, other = h.seed['people'][:2]
    policy = made('duties_per_week', [
        {'starts_on': '2026-10-06', 'numbers': {'max': n(5, 'high')}},
        {'who': person(subject), 'numbers': {'max': n(3, None)}},
        {'who': person(other), 'numbers': {'max': n(4, 'medium')}},
    ])
    policy['department_id'] = data['workspace']['department_id']
    if live:
        data['_live_safety_staleness'] = {'policies': [policy]}
    else:
        data['policies'] = [policy]
    before = manifest(data, include_review=True)
    lines = policy['definition']['rule']['lines']
    lines[2]['numbers']['max']['value'] = 2
    advisory = manifest(data, include_review=True)
    assert advisory['token'] != before['token']
    assert advisory['review_token'] == before['review_token']
    lines[0]['starts_on'] = '2026-10-07'
    changed = manifest(data, include_review=True)
    assert changed['review_token'] != advisory['review_token']
    assert changed['token'] != advisory['token']


def test_advisory_strength_sharing_a_mandatory_cap_preserves_submission(h):
    from packages.contracts.schemas import PolicyDefinition
    from .test_rule_catalogue_api import approve, line, propose
    from .test_rule_lines_inherit import n

    dates = {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    category = {'conditions': [{'field': 'category_ids', 'values': [h.seed['trainee_category']]}]}
    lines = [line(numbers={'max': n(4)}, **dates),
             line(who=category, numbers={'max': n(3), 'target': n(1, 'medium')}, **dates)]
    policy = approve(h, propose(h, 'duties_per_month', lines)['record'])
    w = h.lifecycle(h.shift(h.workspace())['workspace'], 'submit')['workspace']
    before = h.snapshot(w)

    def edit(definition, slot, field, value):
        definition = deepcopy(definition)
        definition['rule']['lines'][1]['numbers'][slot][field] = value
        PolicyDefinition.model_validate(definition)
        return definition

    # Isolate either pool at a fixed revision, even when the snapshot shares rows.
    for live in (False, True):
        for slot, field, value in (('target', 'level', 'high'), ('target', 'value', 2), ('max', 'value', 2)):
            data = deepcopy(before)
            pool = data['_live_safety_staleness'] if live else data
            pool['policies'] = deepcopy(pool['policies'])
            row = next(p for p in pool['policies'] if p['id'] == policy['id'])
            row['definition'] = edit(row['definition'], slot, field, value)
            original = deepcopy(data)
            evidence = manifest(data, include_review=True)
            assert data == original
            assert evidence['token'] != before['fingerprint']
            assert (evidence['review_token'] == before['input_manifest']['review_token']) is (slot == 'target')

    for slot, field, value in (('target', 'level', 'high'), ('max', 'value', 2)):
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, policy['id'])
            row.definition = edit(row.definition, slot, field, value)
            row.revision += 1
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        after = h.snapshot(w)
        caps = sorted(p['definition']['rule']['amount'] for p in active_rules(after)
                      if p['id'] == policy['id'] and p['definition']['severity'] == 'mandatory')
        assert caps == ([3, 4] if slot == 'target' else [2, 4])
        assert after['fingerprint'] != before['fingerprint']
        assert (after['input_manifest']['review_token'] == before['input_manifest']['review_token']) is (slot == 'target')
        with transaction(h.app.state.engine) as db:
            assert reviews.inputs_match(db.get(m.Workspace, w['id']), after) is (slot == 'target')
        before = after


@pytest.mark.parametrize('comparison', ['maximum', 'range', 'minimum'])
def test_submitted_quota_binds_default_and_personal_limits_separately_from_targets(h, comparison):
    from packages.contracts.schemas import PolicyDefinition
    from .test_quota_targets import add_quota, rule
    from .test_rule_catalogue_api import approve

    if comparison == 'maximum':
        policy = add_quota(h, comparison='maximum', amount=4, target_amount=1, target_strength='medium')
        edits = [(('rule', 'target_strength'), 'high'), (('rule', 'target_amount'), 2), (('rule', 'amount'), 3)]
    else:
        listed = comparison == 'range'
        bounds = {'amount': 1, 'maximum_amount': 4} if listed else {'amount': 0, 'target_amount': 2}
        line = {'person_id': h.seed['people'][0]}
        if listed:
            line['settings'] = {'target_amount': 2}
        else:
            line['amount'] = 1
        proposal = h.command('coordinator', 'policy.create', {
            'name': 'Personal quotas', 'owner': 'Test policy owner', 'source': 'Synthetic quota',
            'starts_on': '2020-01-01', 'definition': {'listed_only': listed, 'per_person': [line],
                'rule': rule(starts_on='2026-10-04', ends_on='2026-10-11', comparison=comparison, **bounds)}})
        policy = approve(h, proposal['record'])
        edits = [(('strength',), 'high'),
                 (('per_person', 0, 'settings', 'target_amount') if listed else ('rule', 'target_amount'), 3),
                 (('per_person', 0, 'settings', 'maximum_amount'), 5) if listed else (('per_person', 0, 'amount'), 2)]
    w = h.lifecycle(h.shift(h.workspace())['workspace'], 'submit')['workspace']
    before = h.snapshot(w)

    def edit(definition, path, value):
        changed = target = deepcopy(definition)
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        PolicyDefinition.model_validate(changed)
        return changed

    def check(data, matches):
        original = deepcopy(data)
        evidence = manifest(data, include_review=True)
        assert data == original
        assert evidence['token'] != before['fingerprint']
        assert (evidence['review_token'] == before['input_manifest']['review_token']) is matches
        with transaction(h.app.state.engine) as db:
            assert reviews.inputs_match(db.get(m.Workspace, w['id']), {'input_manifest': evidence}) is matches

    for path, value in edits:
        advisory = path[-1] in ('strength', 'target_strength', 'target_amount')
        for live in (False, True):
            data = deepcopy(before)
            pool = data['_live_safety_staleness'] if live else data
            pool['policies'] = deepcopy(pool['policies'])
            row = next(p for p in pool['policies'] if p['id'] == policy['id'])
            row['definition'] = edit(row['definition'], path, value)
            check(data, advisory)
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, policy['id'])
            row.definition = edit(row.definition, path, value)
            row.revision += 1
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        after = h.snapshot(w)
        check(after, advisory)
        before = after


def test_shared_donor_binds_both_inherited_limits_and_ignores_its_target():
    from packages.domain.input_manifest import live_safety_input
    from .test_rule_lines_inherit import A, BLOCK, L, made, n, person, rank

    policy = made('duties_per_month', [
        {'who': rank(), 'numbers': {'min': n(1, 'medium'), 'max': n(4, 'high'), 'target': n(2, 'medium')}, **BLOCK},
        {'who': person(A), 'numbers': {'min': n(1, None), 'max': n(3, None)}, **BLOCK},
    ])

    def selectors():
        return live_safety_input({}, {'policies': [policy]}, review=True)['selectors']

    before = selectors()
    donor = f"rule:{L(0)}"
    assert before[donor]['numbers'] == {'min': 'medium', 'max': 'high'}
    numbers = policy['definition']['rule']['lines'][0]['numbers']
    numbers['target']['level'] = 'high'
    assert selectors() == before
    for slot in ('min', 'max'):
        original = numbers[slot]['level']
        numbers[slot]['level'] = 'mandatory'
        assert selectors() != before
        numbers[slot]['level'] = original


@pytest.mark.parametrize('reverse', [False, True])
def test_live_hold_checks_each_active_revision_in_either_order(reverse):
    from packages.domain.input_manifest import digest, live_safety_input
    from .test_rule_lines_inherit import made, n

    older = made('duties_per_week', [{'numbers': {'max': n(4)}}])
    newer = {**made('duties_per_week', [{'numbers': {'max': n(3)}}]), 'revision': 2}
    rows = [older, newer] if not reverse else [newer, older]
    before = live_safety_input({}, {'policies': rows})

    def check(changed, expected):
        after = live_safety_input({}, {'policies': changed})
        assert (digest(before) != digest(after)) is expected
        assert rules_changed([{'kind': 'live_safety', 'before': before, 'after': after}]) is expected

    check(rows[::-1], False)
    for index in range(2):
        changed = deepcopy(rows)
        changed[index]['definition']['rule']['lines'][0]['numbers']['max']['value'] = 1
        check(changed, True)
        check(rows[:index] + rows[index + 1:], True)


@pytest.mark.parametrize('remove_binding', [False, True])
def test_live_rule_hold_distinguishes_a_local_binding_from_a_governed_edit(rule_snapshot, remove_binding):
    from packages.domain.input_manifest import live_safety_input

    live = rule_snapshot['_live_safety_staleness']
    policy, = live['policies']
    bound = {**rule_snapshot, 'workspace': {**rule_snapshot['workspace'],
             'rule_adjustments': [{'policy_id': policy['id']}]}}

    def changed(prior, current):
        before, after = (current, prior) if remove_binding else (prior, current)
        return rules_changed([{'kind': 'live_safety', 'before': before, 'after': after}])

    before = live_safety_input(rule_snapshot, live)
    after = live_safety_input(bound, live)
    assert before != after
    assert not changed(before, after)

    edited_live = deepcopy(live)
    edited_policy, = edited_live['policies']
    edited_policy['definition']['rule']['maximum'] = 4
    edited_policy['revision'] += 1
    revised = live_safety_input(bound, edited_live)
    assert [snapshot['policies'][0]['definition']['rule']['maximum']
            for snapshot in (before, after, revised)] == [5, 5, 4]
    assert changed(before, revised)
    assert changed(after, revised)


def test_projection_aliases_distinguish_roles_and_keep_bound_identity(rule_snapshot):
    from apps.api.workspace_baselines import _distinct_live_policy, _projected_policy_alias

    policy, = rule_snapshot['policies']
    source = policy['id']
    roles = ('captured-safety', 'mandatory-recheck', 'current-scope', 'zero-limit',
             'strictest', 'strictest-mandatory')
    renamed = {**policy, 'name': 'Updated label', 'revision': policy['revision'] + 1}
    copies = [_projected_policy_alias(policy, set(), role=role) for role in roles]
    assert len({source, *(copy['id'] for copy in copies)}) == len(roles) + 1
    for role, copy in zip(roles, copies, strict=True):
        assert copy['_source_policy_id'] == source
        assert _projected_policy_alias(renamed, set(), role=role)['id'] == copy['id']
        assert _projected_policy_alias(policy, {source}, role=role) == _distinct_live_policy(policy)
        assert _projected_policy_alias(renamed, {source}, role=role) == _distinct_live_policy(renamed)
    assert _distinct_live_policy(renamed)['id'] != _distinct_live_policy(policy)['id']


@pytest.mark.parametrize('reverse', [False, True])
def test_safety_overlay_preserves_each_concurrent_live_restriction(h, reverse):
    from apps.api.workspace_baselines import _distinct_live_policy, latest, live_safety_inputs, verify

    policy = h.policy({'kind': 'restriction', 'weekdays': [2]})
    draft = h.workspace()
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft['id'])
        inputs = verify(latest(db, workspace.id))
        saved = next(row for row in inputs['policies'] if row['id'] == policy['id'])
        live = []
        for offset, day in enumerate((3, 4), 1):
            row = {**deepcopy(saved), 'revision': saved['revision'] + offset}
            row['definition']['rule']['weekdays'] = [day]
            live.append(row)
        if reverse:
            live.reverse()
        frozen = {**inputs, 'policies': [saved]}
        current = {**inputs, 'policies': live}
        original = deepcopy((frozen, current))
        result = live_safety_inputs(db, workspace, frozen, current=current, include_mandatory=True)

    copies = active_rules(result['policies'])
    assert [r['definition']['rule']['weekdays'][0] for r in copies] == ([2, 4, 3] if reverse else [2, 3, 4])
    assert [r['id'] for r in copies] == [saved['id'], *(_distinct_live_policy(r)['id'] for r in live)]
    assert [r['revision'] for r in copies] == [saved['revision'], *(r['revision'] for r in live)]
    assert all(r['_source_policy_id'] == saved['id'] for r in copies[1:])
    assert (frozen, current) == original


@pytest.mark.parametrize('changed_days', [
    pytest.param({3, 4}, id='both'), pytest.param({3}, id='thursday'),
    pytest.param({4}, id='friday'), pytest.param(set(), id='neither'),
])
@pytest.mark.parametrize('reverse', [False, True])
def test_current_safety_scope_is_selected_per_concurrent_revision(h, changed_days, reverse):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from apps.api.workspace_baselines import _distinct_live_policy, latest, live_safety_inputs, verify
    from packages.domain.conditions import reported_rule_id, safety_scope_inputs
    from packages.domain.validation import blocking_restrictions

    changed = h.configure('programmes', {'name': 'Later programme', 'starts_on': '2026-10-10'})['record']['id']
    stable = h.configure('programmes', {'name': 'Continuing programme', 'starts_on': '2026-10-04'})['record']['id']
    person, other = h.seed['people'][:2]
    policy = h.policy({'kind': 'restriction', 'weekdays': [2]}, {'programme_id': stable})
    draft = h.workspace()
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft['id'])
        inputs = verify(latest(db, workspace.id))
        saved = next(row for row in inputs['policies'] if row['id'] == policy['id'])
        # The database stores one active row per id. Supply concurrent revisions in memory.
        live = {}
        for day in ([4, 3] if reverse else [3, 4]):
            row = {**deepcopy(saved), 'revision': saved['revision'] + day - 2}
            row['definition']['rule']['weekdays'] = [day]
            row['definition']['scope']['programme_id'] = changed if day in changed_days else stable
            live[day] = row
        memberships = [{'id': programme, 'person_id': person, 'programme_id': programme,
                        'department_id': workspace.department_id, 'withdrawn': False,
                        'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
                       for programme in (changed, stable)]
        frozen = {**inputs, 'policies': [saved], 'programme_memberships': memberships}
        current = {**frozen, 'policies': list(live.values()), 'programmes': {
            **inputs['programmes'], changed: {**inputs['programmes'][changed], 'starts_on': '2026-10-04'},
        }}
        original = deepcopy((frozen, current))
        result = live_safety_inputs(db, workspace, frozen, current=current, include_mandatory=True)

    # Captured and ordinary rows precede the extra current-scope rows, in source order within each basis.
    order = [2, *(day for day in live if day not in changed_days), *(day for day in live if day in changed_days)]
    ids = {2: saved['id'], **{day: _distinct_live_policy(row)['id'] for day, row in live.items()}}
    revisions = {2: saved['revision'], **{day: row['revision'] for day, row in live.items()}}
    copies = active_rules(result)
    for rows in (result['policies'], copies):
        assert [row['definition']['rule']['weekdays'][0] for row in rows] == order
        assert [row['id'] for row in rows] == [ids[day] for day in order]
        assert [row.get('_source_policy_id', row['id']) for row in rows] == [saved['id']] * 3
        assert [row['revision'] for row in rows] == [revisions[day] for day in order]
        assert [bool(row.get('_current_safety_scope')) for row in rows] == [day in changed_days for day in order]
        assert all(not row.get('_skip_safety_scope') for row in rows)

    for day, row in zip(order, copies, strict=True):
        scope = row['definition']['scope']
        basis = safety_scope_inputs(result, scope)
        assert scope['programme_id'] == (changed if day in changed_days else stable)
        assert basis['programmes'][changed]['starts_on'] == ('2026-10-04' if day in changed_days else '2026-10-10')
        if day in changed_days:
            assert reported_rule_id(row) == saved['id']

    zone = ZoneInfo(result['organisation']['timezone'])
    for day in (2, 3, 4, 5):
        start, end = (datetime(2026, 10, 5 + day, hour, tzinfo=zone) for hour in (9, 10))
        shift = {'id': f'duty-{day}', 'assignment_type_id': h.seed['type'], 'start': start.isoformat(),
                 'end': end.isoformat(), 'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]]}
        assert [row['id'] for row in blocking_restrictions(result, person, shift, start, end, policies=copies)] == (
            [ids[day]] if day in ids else [])
        assert not list(blocking_restrictions(result, other, shift, start, end, policies=copies))
    assert (frozen, current) == original


def test_zero_overlay_alias_preserves_version_bound_source(rule_snapshot):
    from apps.api.workspace_baselines import _distinct_live_policy, _overlay_zero_limits

    frozen, = rule_snapshot['policies']
    current = {**deepcopy(frozen), 'revision': frozen['revision'] + 1}
    source = current['id']
    current['definition']['rule']['maximum'] = 0
    baseline = deepcopy((frozen, current))
    for bound in (set(), {source}):
        normal, zero = _overlay_zero_limits([frozen], [current], bound_ids=bound)
        assert normal == frozen
        assert (zero['_source_policy_id'], zero['revision']) == (source, current['revision'])
        assert [row['definition']['rule']['maximum'] for row in active_rules([normal, zero])] == [5, 0]
        if bound:
            assert zero['id'] == _distinct_live_policy(current)['id']
        else:
            renamed = {**current, 'revision': current['revision'] + 1, 'name': 'Updated label'}
            _, new_zero = _overlay_zero_limits([frozen], [renamed])
            assert new_zero['id'] == zero['id'] != source
    assert (frozen, current) == baseline


@pytest.mark.parametrize('same_person', [False, True])
@pytest.mark.parametrize('reverse', [False, True])
def test_fair_share_measures_exclusions_from_the_matching_revision(same_person, reverse):
    from packages.domain.conditions import source_index
    from packages.domain.fairness import balance_goals, goal_intervals, measurement_context, rota_dates
    from .test_rule_lines_inherit import A, B, made, n, person

    def share(**fields):
        return {'numbers': {'apply': n(None, 'medium')}, 'settings': {'balance_goal': {'metric': 'duties'}}, **fields}

    excluded = {1: A, 2: A if same_person else B}
    rows = [{**made('fair_share', [share(), share(who=person(pid))]), 'revision': revision}
            for revision, pid in excluded.items()]
    data = {'policies': rows[::-1] if reverse else rows, 'people': {A: {}, B: {}},
            'workspace': {'department_id': 'd', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'},
            'organisation': {'timezone': 'UTC'},
            'memberships': [{'department_id': 'd', 'person_id': p, 'starts_on': '2026-01-01'} for p in (A, B)]}
    original = deepcopy(data)
    for pool in (data, {**data, 'policies': active_rules(data)}):
        goals = [goal for goal in balance_goals(pool) if goal['template_line']['line'] == 0]
        assert len(goals) == 2
        for goal in goals:
            audience = {p for p in (A, B) if goal_intervals(pool, goal, p, *rota_dates(pool))}
            assert audience == {A, B} - {excluded[goal['revision']]}
        assert len(source_index(measurement_context(pool)['policies'])[1]) == 4
    assert data == original


@pytest.mark.parametrize('cover', [True, False])
def test_submitted_mixed_safety_keeps_each_distinct_obligation_once(h, cover):
    from packages.contracts.schemas import PolicyDefinition
    from packages.domain.validation import evaluate
    from .test_rule_catalogue_api import approve, line, person, propose
    from .test_rule_lines_inherit import n

    first, second = h.seed['people'][:2]
    if cover:
        lines = [line(numbers={'min': n(1), 'target': n(2, 'medium')})]
        proposal = propose(h, 'people_per_session', lines, catalogue_version=1)
    else:
        block = {'metric': 'duties', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
        lines = [line(numbers={'max': n(4), 'target': n(2, 'medium')}, settings={'block_quota': block}),
                 line(who=person(second), numbers={'apply': {'value': None}}, settings={'restriction': {}})]
        proposal = propose(h, 'workload_limit', lines, catalogue_version=2)
    policy = approve(h, proposal['record'])
    w = h.lifecycle(h.shift(h.workspace())['workspace'], 'submit')['workspace']
    before = h.snapshot(w)

    def obligations(data):
        return sorted((p['definition']['rule']['kind'], p['definition']['rule'].get('minimum'),
                       p['definition']['rule'].get('amount')) for p in active_rules(data)
                      if p.get('_source_policy_id', p['id']) == policy['id'] and p['definition']['severity'] == 'mandatory')

    original = [('minimum_cover', 1, None)] if cover else [('block_quota', None, 4), ('restriction', None, None)]
    assert obligations(before) == original
    for edit in ('strength', 'target', 'limit', 'scope'):
        definition = deepcopy(policy['definition'])
        lines = definition['rule']['lines']
        numbers = lines[0]['numbers']
        if edit == 'strength':
            numbers['target']['level'] = 'high'
        elif edit == 'target':
            numbers['target']['value'] = 3
        elif edit == 'limit':
            numbers['min' if cover else 'max']['value'] = 2 if cover else 3
        elif cover:
            lines[0]['starts_on'] = '2026-10-05'
        else:
            lines[1]['who'] = person(first)
        PolicyDefinition.model_validate(definition)
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, policy['id'])
            row.definition = definition
            row.revision += 1
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        after = h.snapshot(w)
        changed = edit in ('limit', 'scope')
        assert after['fingerprint'] != before['fingerprint']
        expected = original
        if edit == 'limit':
            expected = (original + [('minimum_cover', 2, None)] if cover else
                        [('block_quota', None, 3), ('restriction', None, None)])
        elif edit == 'scope':
            expected = original + [original[-1]]
        assert obligations(after) == expected
        target, = [p['definition'] for p in active_rules(after)
                   if p['id'] == policy['id'] and p['definition']['severity'] == 'advisory']
        assert target['strength'] == numbers['target']['level']
        assert target['rule']['minimum' if cover else 'amount'] == numbers['target']['value']
        invalid = edit == ('limit' if cover else 'scope')
        assert evaluate(deepcopy(after))['valid'] is not invalid
        assert (after['input_manifest']['review_token'] != before['input_manifest']['review_token']) is changed
        with transaction(h.app.state.engine) as db:
            assert reviews.inputs_match(db.get(m.Workspace, w['id']), after) is not changed
        listed = h.get('approver', '/api/workspaces?limit=50&offset=0')['workspaces']
        assert next(item for item in listed if item['id'] == w['id'])['outdated'] is changed


def test_mixed_safety_overlay_preserves_captured_targets_and_independent_bindings(h):
    from apps.api.workspace_baselines import latest, live_safety_inputs, verify
    from .test_rule_lines_inherit import made, n

    draft = h.workspace()
    rule = made('people_per_session', [{'numbers': {'min': n(1), 'target': n(2, 'medium')}}])
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft['id'])
        rule['department_id'] = workspace.department_id
        inputs = verify(latest(db, workspace.id))
        saved = {**inputs, 'policies': [rule]}
        revised = {**deepcopy(rule), 'revision': 2}
        revised['definition']['rule']['lines'][0]['numbers']['target'] = n(3, 'high')
        current = {**inputs, 'policies': [revised]}
        original = deepcopy((saved, current))

        def overlay(source, review):
            result = live_safety_inputs(db, workspace, source, current=current, include_mandatory=True,
                                        current_mandatory=review)
            return sorted((p['revision'], p['definition']['rule']['minimum']) for p in active_rules(result['policies']))

        assert overlay(saved, False) == [(1, 1), (1, 2)]
        assert overlay(saved, True) == [(2, 1), (2, 3)]
        bound = {**saved, 'exceptions': [{'policy_id': rule['id'], 'policy_revision': 1, 'status': 'approved'}]}
        assert overlay(bound, True) == [(1, 1), (2, 1), (2, 3)]
        assert (saved, current) == original


def _draft_target(h, cover):
    from .test_rule_catalogue_api import approve, line, person, propose
    from .test_rule_lines_inherit import n

    if cover:
        kind, version = 'people_per_session', 1
        lines = [line(numbers={'min': n(1), 'target': n(2, 'medium')})]
    else:
        kind, version = 'workload_limit', 2
        block = {'metric': 'duties', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
        lines = [line(numbers={'max': n(4), 'target': n(2, 'medium')}, settings={'block_quota': block}),
                 line(who=person(h.seed['people'][1]), numbers={'apply': {'value': None}}, settings={'restriction': {}})]
    original = approve(h, propose(h, kind, lines, catalogue_version=version)['record'])
    lines[0]['numbers']['target'] = n(3, 'high')
    return original, lines


def _check_draft_target(data, source, limits, restrictions=0, *, refreshed=False, valid=True):
    from packages.domain.score import score_review_lines
    from packages.domain.validation import evaluate

    original = deepcopy(data)
    line_id = source['definition']['rule']['lines'][0]['id']
    copies = [p for p in active_rules(data) if (p.get('template_line') or {}).get('id') in
              {line['id'] for line in source['definition']['rule']['lines']}]
    assert data == original
    target, = [p for p in copies if p['definition']['severity'] == 'advisory']
    number = 'minimum' if target['kind'] == 'minimum_cover' else 'amount'
    strength = 'high' if refreshed else 'medium'
    assert target['id'] == source['id']
    assert target['definition']['strength'] == strength
    assert target['definition']['rule'][number] == (3 if refreshed else 2)
    assert sorted(p['definition']['rule'][number] for p in copies
                  if p['kind'] != 'restriction' and p['definition']['severity'] == 'mandatory') == limits
    assert sum(p['kind'] == 'restriction' for p in copies) == restrictions
    report = evaluate(deepcopy(data))
    assert report['valid'] is valid
    scored = score_review_lines(deepcopy(data), report)
    goal, = [line for line in scored['lines'] if line['line_id'] == line_id]
    assert (goal['rule_id'], goal['level']) == (source['id'], strength)
    return goal['weight'], goal['lost_points']


@pytest.mark.parametrize('cover', [True, False])
def test_draft_combined_edits_keep_only_the_captured_target(h, cover):
    from packages.contracts.schemas import PolicyDefinition
    from .test_rule_catalogue_api import person
    from .test_rule_lines_inherit import n

    policy, _ = _draft_target(h, cover)
    draft = h.shift(h.workspace())['workspace']
    original = [1] if cover else [4]
    _check_draft_target(h.snapshot(draft), policy, original, int(not cover))
    for edit in ('limit', 'scope', 'target'):
        definition = deepcopy(policy['definition'])
        lines = definition['rule']['lines']
        numbers = lines[0]['numbers']
        numbers['target'] = n(3, 'high')
        if edit == 'limit':
            numbers['min' if cover else 'max']['value'] = 2 if cover else 3
        elif edit == 'scope':
            if cover:
                lines[0]['starts_on'] = '2026-10-05'
            else:
                lines[1]['who'] = person(h.seed['people'][0])
        PolicyDefinition.model_validate(definition)
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, policy['id'])
            row.definition = definition
            row.revision += 1
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        limits = original
        if edit == 'limit':
            limits = [1, 2] if cover else [3, 4]
        elif edit == 'scope' and cover:
            limits = [1, 1]
        _check_draft_target(h.snapshot(draft), policy, limits, 0 if cover else 1 + (edit == 'scope'),
                            valid=edit != ('limit' if cover else 'scope'))
    refreshed = h.refresh_draft_baseline(draft)
    _check_draft_target(h.snapshot(refreshed), policy, original, int(not cover), refreshed=True)


@pytest.mark.parametrize('cover', [True, False])
@pytest.mark.parametrize('tighten', [False, True])
def test_draft_target_waits_for_refresh_after_independent_activation(h, cover, tighten):
    from apps.api.input_changes import changed_facts
    from .test_rule_catalogue_api import approve, propose

    policy, lines = _draft_target(h, cover)
    draft = h.shift(h.workspace())['workspace']
    w = h.lifecycle(h.shift(h.workspace())['workspace'], 'submit')['workspace']
    before = h.snapshot(draft)
    original = [1] if cover else [4]
    score = _check_draft_target(before, policy, original, int(not cover))
    if tighten:
        lines[0]['numbers']['min' if cover else 'max']['value'] = 2 if cover else 3
    rule = policy['definition']['rule']
    proposed = propose(h, rule['id'], lines, catalogue_version=rule.get('catalogue_version', 1),
                       revision=policy['revision'], policy_id=policy['id'])['record']
    assert proposed['id'] != policy['id']
    for activated in (False, True):
        if activated:
            successor = approve(h, proposed)
        data, submitted = h.snapshot(draft), h.snapshot(w)
        assert data['fingerprint'] != before['fingerprint']
        with transaction(h.app.state.engine) as db:
            assert not reviews.inputs_match(db.get(m.Workspace, w['id']), submitted)
            facts = changed_facts(db, before, data, data['workspace']['department_id'], 0)
            assert rules_changed(facts) is activated
        changed = activated and tighten
        limits = ([1, 2] if cover else [3, 4]) if changed else original
        observed = _check_draft_target(data, policy, limits, int(not cover), valid=not (changed and cover))
        if not changed:
            assert observed == score
    stale = h.lifecycle(w, 'approve', 'approver', status=409)
    assert stale['error']['code'] == 'STALE_INPUTS'
    refreshed = h.refresh_draft_baseline(draft)
    current = [2 if cover else 3] if tighten else original
    new_score = _check_draft_target(h.snapshot(refreshed), successor, current, int(not cover),
                                   refreshed=True, valid=not (tighten and cover))
    assert new_score[0] > score[0]
    if tighten and cover:
        assert h.lifecycle(refreshed, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    else:
        review = h.lifecycle(refreshed, 'submit')['workspace']
        assert h.lifecycle(review, 'approve', 'approver')['workspace']['status'] == 'approved'


@pytest.mark.parametrize('personal', [False, True])
def test_captured_quota_target_survives_a_live_limit_and_zero_until_refresh(h, personal):
    from packages.contracts.schemas import PolicyDefinition
    from packages.domain.solver_resume import pack, pack_field, unpack
    from packages.domain.validation import evaluate
    from .test_quota_targets import add_quota, rule
    from .test_rule_catalogue_api import approve

    subject = h.seed['people'][0]
    if personal:
        proposal = h.command('coordinator', 'policy.create', {
            'name': 'Personal quotas', 'owner': 'Test policy owner', 'source': 'Synthetic quota',
            'starts_on': '2020-01-01', 'definition': {'listed_only': True,
                'per_person': [{'person_id': subject, 'settings': {'target_amount': 2}}],
                'rule': rule(starts_on='2026-10-04', ends_on='2026-10-11', comparison='maximum', amount=4)}})
        quota = approve(h, proposal['record'])
    else:
        quota = add_quota(h, comparison='maximum', amount=4, target_amount=2)

    def edit(cap, target):
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, quota['id'])
            definition = deepcopy(row.definition)
            definition['rule']['amount'] = cap
            if personal:
                definition['per_person'][0]['settings']['target_amount'] = target
            else:
                definition['rule']['target_amount'] = target
            PolicyDefinition.model_validate(definition)
            row.definition = definition
            row.revision += 1
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    draft = h.shift(h.workspace())['workspace']

    def check(workspace, limits, target):
        data = h.snapshot(workspace)
        original = deepcopy(data)
        rows = [p for p in data['policies'] if p.get('_source_policy_id', p['id']) == quota['id']]
        for policies in (rows, unpack(pack(rows), None), unpack(pack_field(rows), None)):
            parts = active_rules(policies)
            assert sorted(p['definition']['rule']['amount'] for p in parts
                          if p['definition']['severity'] == 'mandatory') == limits
            goal, = [p for p in parts if p['definition']['severity'] == 'advisory']
            assert goal['id'] == quota['id'] and goal['definition']['rule']['amount'] == target
        assert data == original
        report = evaluate(deepcopy(data))
        assert report['valid'] is (0 not in limits)
        assert sorted((r['comparison'], r['amount']) for r in report['quota_report']['rows']
                      if r['person_id'] == subject and r['policy_id'] == quota['id']) == [
                          *(('maximum', cap) for cap in limits), ('target', target)]

    check(draft, [4], 2)
    edit(3, 3)
    check(draft, [3, 4], 2)
    edit(0, 0)
    check(draft, [0, 4], 2)
    check(h.refresh_draft_baseline(draft), [0], 0)


def test_draft_keeps_a_changed_advisory_catalogue_goal_until_refresh(h):
    draft = h.shift(h.workspace())['workspace']

    def workload(workspace):
        goal, = [p for p in active_rules(h.snapshot(workspace))
                 if p['kind'] == 'balance_goal' and p['definition']['rule']['metric'] == 'workload']
        return goal['id'], goal['revision'], goal['definition']['strength']

    ident, revision, strength = workload(draft)
    assert strength == 'medium'
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, ident)
        definition = deepcopy(row.definition)
        line, = [line for line in definition['rule']['lines']
                 if (line.get('settings') or {}).get('balance_goal', {}).get('metric') == 'workload']
        line['numbers']['apply']['level'] = 'high'
        row.definition = definition
        row.revision += 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    assert workload(draft) == (ident, revision, 'medium')
    assert workload(h.refresh_draft_baseline(draft)) == (ident, revision + 1, 'high')
