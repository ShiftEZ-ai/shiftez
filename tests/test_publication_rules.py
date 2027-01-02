"""A published rota is read with the rules and exceptions it was checked with when it was published (#4324)."""
from datetime import timedelta
import json
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm.attributes import set_committed_value

from apps.api import models as m, publication_rules
from apps.api.db import transaction
from apps.worker import main as worker
from packages.contracts.schemas import PUBLISHED_RULES_UNKNOWN
from packages.domain.time import aware
from tests.clock_support import freeze_clock
from tests.governance_support import identity
from tests.test_cover_lead_alerts import cover_notes, record_absence, reopen
from tests.test_fairness import ledger
from tests.test_rule_catalogue_api import approve, line, propose
from tests.test_scheduling_facts_api import decide, workload
from tests.unit_seed import fast_shift, fast_workspace

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
START, END = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'


def duty(h, w, day=6, people=None, **more):
    return fast_shift(h, w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00', people=people, **more)['workspace']


def rules(h, workspace):
    """What a reader of this rota's rules gets: each rule in force with its numbers, the exceptions and personal limits."""
    data = h.snapshot(workspace)
    return (sorted((p['id'], p['revision'], str(p['definition']['rule'].get('hours')), str(p['definition'].get('scope')))
                   for p in data['policies'] if p['status'] == 'active'),
            sorted(row['id'] for row in data['exceptions'] if row['status'] == 'approved'),
            sorted((row['id'], row['revision'], str(row['data']['line']['numbers'])) for row in data['scheduling_facts']
                   if row['status'] == 'active'))


def ready(h, workspace):
    workspace = h.lifecycle(h.detail(workspace)['workspace'], 'submit')['workspace']
    return h.lifecycle(workspace, 'approve', 'approver')['workspace']


def recheck(h, publication_id):
    found = h.get('coordinator', f'/api/publications/{publication_id}/coverage')['evaluation']['findings']
    return sorted((row['code'], row['severity']) for row in found)


def rest(h, hours, replaces=None):
    proposal = h.command('coordinator', 'policy.create', {'name': f'Rest {hours}', 'owner': 'Test policy owner',
        'source': 'Constructed fixture', 'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'min_rest', 'hours': hours},
            'scope': {}, 'severity': 'mandatory', **({'replaces_id': replaces} if replaces else {})}})['record']
    return h.command('approver', 'policy.activate', {'reason': 'Independent review'}, proposal['id'], proposal['revision'])['record']


def retire(h, policy):
    identity(h, 'second_approver', ['approver'])
    for role in ('approver', 'second_approver'):
        row = h.command(role, 'policy.retire', {'reason': 'Synthetic retirement'}, policy['id'], policy['revision'])['record']
        if row['status'] == 'retired':
            return row
    raise AssertionError('The rule is still in force')


def goal(h, people, ident=None):
    row = line(who={'conditions': [{'field': 'person_ids', 'values': people}]}, numbers={'apply': {'value': None, 'level': 'medium'}},
               settings={'balance_goal': {'metric': 'duties', 'period': 'rota', 'share_by': 'equal'}})
    return approve(h, propose(h, 'fair_share', [{**row, **({'id': ident} if ident else {})}])['record'])


def exception(h, policy, person):
    row = h.command('coordinator', 'exception.create', {'policy_id': policy['id'], 'person_id': person,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'reason': 'Synthetic exception'})['record']
    return h.command('approver', 'exception.approve', {'reason': 'Synthetic exception'}, row['id'], row['revision'])['record']


def personal_limit(h, maximum, before=None):
    value = workload(h, maximum) if before is None else {**workload(h, maximum), 'replaces_id': before['id'],
                                                         'expected_revision': before['revision']}
    if before is not None:
        value['line']['id'] = before['data']['line']['id']
    return decide(h, h.command('coordinator', 'person.workload.propose', value)['fact'])['fact']


def listed(h, catalogue_id, numbers):
    return approve(h, propose(h, catalogue_id, [line(numbers=numbers)])['record'])


def change_in_the_gap(h, change):
    """Prepare the rule, make the draft, then change the rule; returns the draft."""
    people, before = h.seed['people'], None
    if change in ('rest changed', 'rest removed'):
        before = rest(h, 9)
    elif change == 'rest approved again':
        before = retire(h, rest(h, 9))
    elif change == 'goal changed':
        before = goal(h, people[:2])
    elif change == 'personal limit changed':
        before = personal_limit(h, 3)
    elif change == 'exception approved':
        before = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, exception=True)
    draft = duty(h, fast_workspace(h, 'Gap rota'))
    if change == 'exception approved':
        draft = duty(h, draft, 7)
        exception(h, before, people[0])
    elif change == 'rest added':
        rest(h, 40)
    elif change == 'rest changed':
        rest(h, 40, before['id'])
    elif change == 'rest approved again':
        restored = h.command('approver', 'policy.restore', {'reason': 'Independent review'}, before['id'], before['revision'])
        assert restored['record']['status'] == 'active'
    elif change == 'rest removed':
        retire(h, before)
    elif change == 'personal limit changed':
        personal_limit(h, 2, before)
    elif change == 'advisory catalogue limit added':
        listed(h, 'duties_per_week', {'max': {'value': 1, 'level': 'medium'}})
    elif change == 'cover target added':
        listed(h, 'people_per_session', {'target': {'value': 3, 'level': 'medium'}})
    elif change == 'advisory limit for a person added':
        h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'person_id': people[0]}, severity='advisory')
    elif change == 'goal added':
        goal(h, people)
    elif change == 'goal changed':
        goal(h, people, before['definition']['rule']['lines'][0]['id'])
    return draft


@BOTH
@pytest.mark.parametrize('change', ['rest added', 'rest changed', 'rest approved again', 'rest removed', 'goal added',
                                    'goal changed', 'advisory catalogue limit added', 'cover target added',
                                    'advisory limit for a person added', 'personal limit changed',
                                    'exception approved'])
def test_a_published_rota_is_read_with_the_rules_it_was_checked_with(h, change):
    draft = ready(h, change_in_the_gap(h, change))
    checked = rules(h, draft)
    publication_id = h.lifecycle(draft, 'publish')['publication_id']
    assert rules(h, draft) == checked
    # The check uses an advisory rule of the Rules page at once, one made for a person only from the next draft on.
    found = {code for code, _ in recheck(h, publication_id)}
    assert ('SCOPED_COVERAGE_GAP' in found) == (change == 'cover target added')
    if change == 'rest changed':  # The old and the new number both bind the draft, so the stricter one wins there too.
        assert {'9.0', '40.0'} <= {row[2] for row in checked[0]}
    if change == 'exception approved':
        assert checked[1] and ('MAX_DUTIES', 'error') not in recheck(h, publication_id)


@BOTH
def test_a_later_publication_keeps_an_earlier_counted_goal(h):
    people = h.seed['people']
    first = goal(h, people[:2])
    november = fast_workspace(h, 'November', '2026-11-01', '2026-12-01')
    for day in ('05', '12'):
        november = fast_shift(h, november, f'2026-11-{day}T08:00:00+02:00', f'2026-11-{day}T12:00:00+02:00')['workspace']
    november = ready(h, november)
    goal(h, people, first['definition']['rule']['lines'][0]['id'])
    publication_id = h.lifecycle(november, 'publish')['publication_id']
    stored = sorted(ledger(h, publication_id=publication_id), key=str)
    assert [row for row in stored if row[2].startswith('goal:')]
    h.publish(duty(h, fast_workspace(h, 'October', '2026-10-04', '2026-11-01'), people=[people[1]]))
    assert sorted(ledger(h, publication_id=publication_id), key=str) == stored


@BOTH
@pytest.mark.parametrize('rule', ['before the draft', 'in the gap'])
def test_the_cover_alert_knows_a_minimum_cover_added_in_the_gap(h, monkeypatch, rule):
    typ = h.configure('assignment_types', {'name': 'Plain duty', 'starts_on': '2026-10-01',
                                           'definition': {'requirements': []}})['record']['id']
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)

    def step(action):
        nonlocal now
        now += timedelta(minutes=1)
        return action()
    cover = lambda: h.policy({'kind': 'minimum_cover', 'minimum': 1}, {'service_ids': h.seed['services'][:1]})
    if rule == 'before the draft':
        step(cover)
    draft = step(lambda: duty(h, fast_workspace(h, 'Alert rota'), typ=typ))
    if rule == 'in the gap':
        step(cover)
    publication_id = step(lambda: h.publish(draft))['publication_id']
    step(lambda: record_absence(h, START, END))
    assert recheck(h, publication_id) == [('SCOPED_COVERAGE_GAP', 'error'), ('UNAVAILABLE', 'error')]
    now = aware(START) - timedelta(hours=24)
    reopen(h, 'coordinator')
    worker.dispatch_pending(h.app.state.engine)
    assert [note['title'] for note in cover_notes(h)] == ['Plain duty needs cover']


@BOTH
def test_changes_after_publishing_count_as_they_did(h):
    """A rule, an exception or a personal limit approved later belongs to the next rota, never to one already published."""
    limit = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, exception=True)
    personal = personal_limit(h, 3)
    draft = duty(h, duty(h, fast_workspace(h, 'Issued rota')), 7)
    publication_id = h.publish(draft)['publication_id']
    issued, found = rules(h, draft), recheck(h, publication_id)
    rest(h, 40)
    exception(h, limit, h.seed['people'][0])
    personal_limit(h, 1, personal)
    assert (rules(h, draft), recheck(h, publication_id)) == (issued, found)


def kept(h):
    with transaction(h.app.state.engine) as db:
        R = m.PublicationRules
        return {row.publication_id: (row.department_id, row.format, row.rules) for row in db.scalars(select(R))}


@BOTH
def test_each_publication_keeps_its_own_unchangeable_row(h):
    first = duty(h, fast_workspace(h, 'First version'))
    first_id = h.publish(first)['publication_id']
    one = kept(h)
    assert set(one) == {first_id} and one[first_id][0] == h.seed['department_id']
    rest(h, 10)
    second = duty(h, fast_workspace(h, 'Second version', base=first_id), 8)
    second_id = h.publish(second)['publication_id']
    both = kept(h)
    assert set(both) == {first_id, second_id} and both[first_id] == one[first_id] and both[second_id][2] != one[first_id][2]
    second = h.detail(second)['workspace']
    for action in ('archive', 'restore'):
        second = h.command('coordinator', 'workspace.' + action, {'reason': 'Synthetic archive'}, second['id'], second['revision'])['workspace']
        assert kept(h) == both
    for statement in ('UPDATE publication_rules SET format = 2', 'DELETE FROM publication_rules'):
        with pytest.raises(DBAPIError, match='immutable publication_rules'):
            with transaction(h.app.state.engine, write=True) as db:
                db.execute(text(statement))


def shape_keys(schema):
    """Every field name a stored rule can have."""
    return set(schema.get('properties') or {}).union(*(shape_keys(row) for row in (schema.get('$defs') or {}).values()))


def test_every_field_of_a_rule_is_kept_or_left_out():
    from packages.contracts import schemas as s
    from packages.contracts.rule_catalogue import RULE_CATALOGUE
    kinds = {model.model_fields['kind'].annotation.__args__[0] for model in s.PRIMITIVE_MODELS}
    numbers = {number for entry in RULE_CATALOGUE for number in entry['numbers']}
    columns = {column.key for column in m.Policy.__mapper__.column_attrs}
    fields = shape_keys(s.PolicyDefinition.model_json_schema()) | kinds | numbers | columns
    assert not fields - publication_rules.KEPT - publication_rules.LEFT_OUT, 'Put a new field on KEPT, or on LEFT_OUT when it holds a name or free text'
    assert not publication_rules.KEPT & publication_rules.LEFT_OUT
    # Inside a definition only the line's note is lost; entry names are kept by their place.
    assert shape_keys(s.PolicyDefinition.model_json_schema()) & publication_rules.LEFT_OUT == {'note', 'entry_names'}
    assert {column.key for column in m.PolicyException.__mapper__.column_attrs} - set(publication_rules.EXCEPTION) == {
        'reason', 'created_at', 'created_by'}


def test_a_kept_rule_has_no_name_and_reads_back_the_same():
    issued = SimpleNamespace(snapshot={'date_sets': {'one': {'entries': [{'name': 'Second day'}, {'name': 'First day'}]}}})
    condition = {'field': 'date_set_ids', 'op': 'any', 'values': ['one'], 'entry_names': ['Second day', 'Gone day']}
    rule = {'id': 'one', 'name': 'Rule of a person', 'owner': 'A person', 'source': 'A letter', 'definition': {
        'rule': {'kind': 'catalogue', 'lines': [{'id': 'two', 'note': 'About a person', 'where': {'conditions': [condition]}}]}}}
    places, unknown = {name: n for n, name in enumerate(publication_rules._entries(issued))}, set()
    kept = publication_rules._clean(rule, places, unknown)
    assert not unknown and not [word for word in ('person', 'day', 'letter') if word in str(kept)]
    [line] = publication_rules._restored(kept, publication_rules._entries(issued), unknown)['definition']['rule']['lines']
    assert line == {'id': 'two', 'where': {'conditions': [{**condition, 'entry_names': ['Second day', '']}]}}


def notes(h, publication_id, rota):
    return (h.get('coordinator', f'/api/publications/{publication_id}/coverage')['rules_note'],
            h.get('coordinator', f"/api/workspaces/{rota['id']}/rules-explained")['rules_note'])


@BOTH
@pytest.mark.parametrize('change', ['nothing', 'exception approved'])
def test_a_publication_without_a_row_never_counts_as_known(h, monkeypatch, change):
    """Issued before the table existed, or by an earlier release during an update; also when no rule changed since the draft."""
    draft = ready(h, change_in_the_gap(h, change))
    with monkeypatch.context() as earlier:
        earlier.setattr(publication_rules, 'keep', lambda *args: None)
        publication_id = h.lifecycle(draft, 'publish')['publication_id']
    assert not kept(h)
    assert notes(h, publication_id, draft) == (PUBLISHED_RULES_UNKNOWN, PUBLISHED_RULES_UNKNOWN)
    assert h.get('staff', f'/api/publications/{publication_id}/coverage')['rules_note'] is None
    assert h.get('coordinator', f"/api/workspaces/{draft['id']}/fix-list")['summary']['rules_note'] == PUBLISHED_RULES_UNKNOWN
    again = h.publish(duty(h, fast_workspace(h, 'Changed rota', base=publication_id), 8, people=[h.seed['people'][1]]))
    assert set(kept(h)) == {again['publication_id']}
    assert notes(h, again['publication_id'], again['workspace']) == (None, None)


def judged(h, publication_id, rota):
    """The note in every answer that checks or lists a published rota's rules anew."""
    get, rota_path = lambda path: h.get('coordinator', path), f"/api/workspaces/{rota['id']}"
    shift = h.detail(rota)['shifts'][0]['id']
    csv = h.client('coordinator').get(f'{rota_path}/quotas').text.splitlines()
    rows = [dict(zip(csv[0].split(','), line.rsplit(',', csv[0].count(',')), strict=False)) for line in csv[1:]]
    return {'coverage': get(f'/api/publications/{publication_id}/coverage')['rules_note'],
            'rules explained': get(f'{rota_path}/rules-explained')['rules_note'],
            'rule map': get(f'{rota_path}/rule-map').get('rules_note'),
            'rules of a session': get(f'{rota_path}/shifts/{shift}/rules')['rules_note'],
            'fix list': get(f'{rota_path}/fix-list')['summary'].get('rules_note'),
            'fix list, short': get(f'{rota_path}/fix-list?view=lean')['summary'].get('rules_note'),
            'summary': get(f'{rota_path}/summary')['fix_list']['summary'].get('rules_note'),
            'score review': get(f'{rota_path}/score-review').get('rules_note'),
            'quota export': get(f'{rota_path}/quotas?format=json').get('rules_note'),
            'quota file': (PUBLISHED_RULES_UNKNOWN if rows and all(PUBLISHED_RULES_UNKNOWN in line for line in csv[1:]) else None)}


def edited(change):
    def damage(row):
        rules = json.loads(json.dumps(row.rules))
        rule = next(p for p in rules['policies'] if p['definition']['rule']['kind'] == 'max_duties')
        change(rules, rule)
        set_committed_value(row, 'rules', rules)
    return damage


UNREADABLE = {
    'a rule kind of a later release': edited(lambda rules, rule: rule['definition']['rule'].update(kind='future_kind')),
    'a catalogue entry of a later release': edited(lambda rules, rule: rule['definition'].update(
        rule={'kind': 'catalogue', 'id': 'future_entry', 'catalogue_version': 2, 'lines': [], 'settings': {}})),
    'a catalogue of a later release': edited(lambda rules, rule: rule['definition'].update(
        rule={'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 9, 'lines': [], 'settings': {}})),
    'a setting of a later release': edited(lambda rules, rule: rule['definition']['rule'].update(window='future_window')),
    'a field of a later release': edited(lambda rules, rule: rule['definition']['rule'].update(future_field=1)),
    'a damaged rule': edited(lambda rules, rule: rule.pop('definition')),
    'a binding that is not found': edited(lambda rules, rule: rules['bindings'].append([rule['id'], 7])),
    'the same rule twice': edited(lambda rules, rule: rules['policies'].append(rule)),
    'the same exception twice': edited(lambda rules, rule: rules['exceptions'].extend(
        [{**dict.fromkeys(publication_rules.EXCEPTION), 'id': rule['id'], 'status': 'retired'}] * 2)),
    'a damaged exception': edited(lambda rules, rule: rules['exceptions'].append({'id': rule['id']})),
    'another format': lambda row: set_committed_value(row, 'format', 2),
    'no content': lambda row: set_committed_value(row, 'rules', None),
    **{f'no {part}': edited(lambda rules, rule, part=part: rules.pop(part)) for part in ('policies', 'exceptions', 'bindings', 'captured')},
    'rules of another shape': edited(lambda rules, rule: rules.update(policies={'one': 1})),
}


@BOTH
def test_a_row_this_release_cannot_read_in_full_is_said_and_never_an_error(h, monkeypatch):
    object.__setattr__(h.settings, 'rate_exports_per_minute', 0)  # Two exports for every damage: more than a person asks for.
    readable = rest(h, 10)
    h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 5,
              'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, {'person_ids': h.seed['people'][:1]})
    draft = ready(h, duty(h, fast_workspace(h, 'Issued rota')))
    publication_id = h.lifecycle(draft, 'publish')['publication_id']
    record_absence(h, START, END)
    known = (rules(h, draft), recheck(h, publication_id))
    assert set(judged(h, publication_id, draft).values()) == {None}
    for name, damage in UNREADABLE.items():
        def damaged(row, _context):
            damage(row)
        event.listen(m.PublicationRules, 'load', damaged)
        try:
            with monkeypatch.context() as release:  # Another release: what the one before remembered is not asked.
                release.setattr(publication_rules, 'SUPPORTED', name, raising=False)
                said = judged(h, publication_id, draft)
                assert [key for key, value in said.items() if value != PUBLISHED_RULES_UNKNOWN] == [], name
                assert recheck(h, publication_id) == known[1], name
                assert readable['id'] in {row[0] for row in rules(h, draft)[0]}, name
        finally:
            event.remove(m.PublicationRules, 'load', damaged)
    assert notes(h, publication_id, draft) == (None, None) and rules(h, draft) == known[0]


@BOTH
def test_a_publication_is_not_made_when_its_rules_cannot_be_saved(h, monkeypatch):
    draft = ready(h, duty(h, fast_workspace(h, 'Issued rota')))

    def stored():
        with h.app.state.engine.connect() as connection:
            return [connection.execute(text(f'SELECT count(*) FROM {table}')).scalar()
                    for table in ('publications', 'publication_rules', 'publication_people', 'fairness_ledger')]
    before = stored()
    with monkeypatch.context() as broken:
        broken.setattr(publication_rules, 'FORMAT', 0)  # The database refuses the row.
        refused = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json={
            'kind': 'workspace.publish', 'payload': {'reason': 'Synthetic publish'}, 'target_id': draft['id'],
            'expected_revision': draft['revision']})
    assert refused.status_code >= 400
    assert stored() == before and h.detail(draft)['workspace']['status'] == 'approved'
    publication_id = h.lifecycle(draft, 'publish')['publication_id']
    assert set(kept(h)) == {publication_id} and notes(h, publication_id, draft) == (None, None)


@BOTH
def test_reading_many_rules_takes_no_more_statements(h):
    rest(h, 10)
    publication_id = h.publish(duty(h, fast_workspace(h, 'Issued rota')))['publication_id']
    statements = []
    for count in (1, 500):
        with transaction(h.app.state.engine) as db:
            row, publication = db.get(m.PublicationRules, publication_id), db.get(m.Publication, publication_id)
            rule = next(p for p in row.rules['policies'] if p['definition']['rule']['kind'] == 'min_rest')
            set_committed_value(row, 'rules', {**row.rules, 'policies': [{**rule, 'id': str(uuid.uuid4())} for _ in range(count)]})
            seen = []
            listen = lambda *args: seen.append(args[2])
            event.listen(h.app.state.engine, 'before_cursor_execute', listen)
            try:
                assert len(publication_rules.checked_rules(db, publication, [])['policies']) == count
            finally:
                event.remove(h.app.state.engine, 'before_cursor_execute', listen)
            statements.append(len(seen))
    assert statements == [1, 1]


@BOTH
def test_a_full_rebuild_and_a_replacement_count_with_the_kept_rules(h):
    from apps.api.services import fairness
    people = h.seed['people']
    first = goal(h, people[:2])
    old = ready(h, duty(h, duty(h, fast_workspace(h, 'October', '2026-10-04', '2026-10-18')), 14))
    goal(h, people, first['definition']['rule']['lines'][0]['id'])
    old_id = h.lifecycle(old, 'publish')['publication_id']
    new = fast_workspace(h, 'From the twelfth', '2026-10-05', '2026-10-25')
    new = h.command('coordinator', 'workspace.resolve_overlap', {'choice': 'replace_from', 'starts_on': '2026-10-12',
                    'reason': 'Synthetic replacement'}, new['id'], new['revision'])['workspace']
    new_id = h.publish(duty(h, new, 15, people=[people[1]]))['publication_id']
    counted = {ident: sorted(ledger(h, publication_id=ident), key=str) for ident in (old_id, new_id)}
    assert all([row for row in rows if row[2].startswith('goal:')] for rows in counted.values())
    with transaction(h.app.state.engine, write=True) as db:
        fairness.backfill(db, h.seed['department_id'])
    assert {ident: sorted(ledger(h, publication_id=ident), key=str) for ident in counted} == counted


def through_the_row(policies, issued=None):
    """The rules as a publication's readers get them, without the names their present rows add."""
    entries, unknown = publication_rules._entries(issued) if issued else [], set()
    kept = publication_rules._clean(policies, {name: place for place, name in enumerate(entries)}, unknown)
    assert not unknown
    back = publication_rules._restored(json.loads(json.dumps(kept)), entries, unknown)
    assert not unknown
    return back


@pytest.mark.parametrize('setting', [{}, {'shortage_only': False}, {'shortage_only': True}])
def test_published_duty_range_preserves_shortage_setting(setting):
    from packages.contracts.schemas import PolicyDefinition
    quota = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'range', 'amount': 2, 'maximum_amount': 3,
             'starts_on': '2026-10-04', 'ends_on': '2026-10-11', **setting}
    definition = {'rule': quota, 'severity': 'mandatory'}
    restored, = through_the_row([definition])
    assert restored == definition
    assert PolicyDefinition.model_validate(restored).rule.shortage_only is setting.get('shortage_only', False)


@pytest.mark.parametrize('setting, credits', [
    ({'independent_minimum': True}, [0, 1]),
    ({'independent_minimum': False}, [1, 1]),
    ({}, [1, 1]),
])
def test_published_occurrence_minima_keep_their_duty_credits(setting, credits):
    from tests.test_occurrence_quotas import overlapping, rows
    data = overlapping([4], independent=False)
    for policy in data['policies']:
        policy['definition']['rule'].update(setting)
    restored = through_the_row(data['policies'])
    for saved, original in zip(restored, data['policies'], strict=True):
        assert 'name' not in saved
        assert saved['definition'] == original['definition']
        saved['name'] = original['name']
    assert sorted(row['actual'] for row in rows({**data, 'policies': restored})) == credits


def without_notes(value):
    if isinstance(value, dict):
        return {key: without_notes(item) for key, item in value.items() if key != 'note'}
    return [without_notes(item) for item in value] if isinstance(value, list) else value


def test_occurrence_quotas_keep_the_selected_date_set_when_published():
    from packages.contracts.schemas import PolicyDefinition

    dates = {'date_set_id': str(uuid.UUID(int=1)), 'starts_on': '2026-10-01', 'repeat': True}
    direct = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 3,
              'window_alignment': 'date_set_occurrence', **dates}
    catalogue = {'kind': 'catalogue', 'catalogue_version': 2, 'id': 'workload_limit', 'on': True,
                 'lines': [{'id': str(uuid.UUID(int=2)), 'measure': 'duties',
                            'period': {'kind': 'date_set_occurrence', **dates},
                            'numbers': {'min': {'value': 3, 'level': 'mandatory'}}}]}
    definitions = [PolicyDefinition.model_validate({'rule': rule}).model_dump(mode='json')
                   for rule in (direct, catalogue)]
    assert through_the_row(definitions) == without_notes(definitions)


def more_kinds(types, ranks, services):
    rank = {'conditions': [{'field': 'category_ids', 'values': ranks[:1]}]}
    return {'handover_overlap': {'service_id': services[0], 'from_type_id': types[0], 'from_start': '08:00',
                                 'to_type_id': types[-1], 'to_start': '12:00', 'minutes': 30},
            'spread_evenly': {'holder': 'supervisors', 'within': 'session', 'mode': 'levelled', 'maximum_gap': 1},
            'supervision_continuity': {'minimum_pairings': 2, 'period_days': 14, 'supervisor_conditions': rank,
                                       'fallback_period_days': 28, 'fallback_minimum_pairings': 1, 'primary_miss_percent': 30},
            'absence_closure': {'auto_close': True, 'exclude_from_workload_targets': False},
            'duty_alternation': {'alternation_unit': 'session', 'sequence_starts_on': '2026-10-01', 'tolerance_units': 1,
                                 'priority_groups': [rank]},
            'weekday_rotation': {}, 'slot_fairness': {'avoid_consecutive_weeks': False, 'tolerance_units': 2},
            'day_pairing_limit': {'maximum': 2, 'window_weeks': 3, 'first_start_time': '08:00', 'first_end_time': '12:00',
                                  'second_where': {'conditions': [{'field': 'assignment_type_ids', 'values': [types[0]]}]}}}


def test_every_kind_of_rule_means_the_same_after_the_row():
    from packages.contracts import schemas as s
    from packages.domain.conditions import active_rules
    from packages.domain.validation import evaluate
    from tests.test_validation_score_wave2_equivalence import every_catalogue_rule
    data = every_catalogue_rule()
    types, ranks = sorted(data['types']), sorted(data['categories'])
    models = {model.model_fields['kind'].annotation.__args__[0]: model for model in s.PRIMITIVE_MODELS}
    # Each entry's rules as the plain rules they stand for, and the kinds no entry of the first catalogue uses.
    rules = {p['definition']['rule']['kind']: {key: value for key, value in p['definition']['rule'].items()
                                               if key in models[p['definition']['rule']['kind']].model_fields}
             for p in active_rules(data['policies'], context=data)}
    for kind, more in more_kinds(types, ranks, sorted(data['services'])).items():
        rules.setdefault(kind, {'kind': kind, **more})
    assert rules.keys() == models.keys()
    del rules['staffing_combinations']  # Never a rule of its own: only a setting of a people-per-session line, above.
    plain = [{**data['policies'][0], 'id': str(uuid.uuid5(uuid.NAMESPACE_URL, kind)), 'kind': kind, 'name': kind,
              'definition': s.PolicyDefinition.model_validate({'rule': rule, 'scope': {}, 'strength': 'high',
                  'severity': 'mandatory' if kind in s.ALWAYS_MANDATORY_KINDS else 'advisory'}).model_dump(mode='json')}
             for kind, rule in rules.items()]
    for policies in (data['policies'], plain):
        back = through_the_row(policies)
        for before, after in zip(policies, back, strict=True):
            assert after['definition'] == without_notes(before['definition'])
            assert without_notes(s.PolicyDefinition.model_validate(after['definition']).model_dump(mode='json')) == after['definition']
        named = [{**after, 'name': before['name']} for before, after in zip(policies, back)]
        first, second = (evaluate({**data, 'policies': rows}) for rows in (policies, named))
        assert first['findings'] and first['findings'] == second['findings']


@pytest.mark.parametrize('size', ['micro', 'department'])
def test_a_whole_department_of_rules_reads_back_the_same(size):
    from packages.contracts import schemas as s
    from scripts.golden_department import command_key, load_department
    spec = load_department(size)

    def resolved(value):
        if isinstance(value, dict):
            return {key: resolved(item) for key, item in value.items()}
        if isinstance(value, list):
            return [resolved(item) for item in value]
        return command_key(spec, value[1:]) if isinstance(value, str) and value.startswith('$') else value
    definitions = [s.PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': row['payload']['catalogue_id'],
        'catalogue_version': row['payload']['catalogue_version'], 'settings': resolved(row['payload'].get('settings') or {}),
        'lines': resolved(row['payload']['lines'])}}).model_dump(mode='json')
        for row in spec['commands'] if row['kind'] == 'rule.propose']
    issued = SimpleNamespace(snapshot={'date_sets': {'set': {'entries': [{'name': name} for name in entry_names(definitions)]}}})
    assert through_the_row(definitions, issued) == without_notes(definitions)


def entry_names(value):
    if isinstance(value, dict):
        return set(value.get('entry_names') or ()).union(*(entry_names(item) for item in value.values()))
    return set().union(*map(entry_names, value)) if isinstance(value, list) else set()


@BOTH
def test_a_field_that_was_not_kept_is_said_and_a_missing_rule_row_does_not_stop_a_read(h, monkeypatch):
    rest(h, 10)
    draft = ready(h, duty(h, fast_workspace(h, 'Issued rota')))
    with monkeypatch.context() as newer:
        newer.setattr(publication_rules, 'KEPT', publication_rules.KEPT - {'exception_allowed'})
        publication_id = h.lifecycle(draft, 'publish')['publication_id']
    assert kept(h)[publication_id][2]['incomplete'] == ['exception_allowed']
    coverage = h.get('coordinator', f'/api/publications/{publication_id}/coverage')
    assert coverage['rules_note'] == PUBLISHED_RULES_UNKNOWN
    with transaction(h.app.state.engine) as db:
        row = db.get(m.PublicationRules, publication_id)
        nothing_listed = SimpleNamespace(get=lambda *_: row, execute=lambda _: [])
        found = publication_rules.checked_rules(nothing_listed, db.get(m.Publication, publication_id), [])
    assert {p['name'] for p in found['policies']} == {'Rule no longer listed'}


@BOTH
def test_the_saved_rules_stay_out_of_the_check_and_the_publication(h):
    from apps.api.services import planning
    from apps.api.snapshots import publication_snapshot
    from packages.domain.input_manifest import manifest
    rest(h, 10)
    draft = ready(h, duty(h, fast_workspace(h, 'Issued rota')))
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft['id'])
        for reuse in (False, True, True):  # The last one is answered by the writer's own copy of the snapshot.
            result, data = planning.review_gate_check(db, workspace, reuse=reuse, current_openings=True)
            assert data['_checked_rules']['policies'] and '_checked_rules' not in json.dumps(result, default=str)
        bare = {key: value for key, value in data.items() if key != '_checked_rules'}
        assert manifest(bare, include_review=True)['token'] == manifest(data, include_review=True)['token'] == data['fingerprint']
        assert '_checked_rules' not in publication_snapshot(db, workspace, result, data=data)
        assert '_checked_rules' not in planning.review_gate_check(db, workspace, reuse=True)[1]
    publication_id = h.lifecycle(draft, 'publish')['publication_id']
    h.get('coordinator', f'/api/publications/{publication_id}/coverage')
    with h.app.state.engine.connect() as connection:
        for table in ('publications', 'workspaces', 'workspace_read_projections', 'jobs', 'audit_events', 'command_receipts', 'outbox'):
            assert '_checked_rules' not in str(connection.execute(text(f'SELECT * FROM {table}')).all()), table
