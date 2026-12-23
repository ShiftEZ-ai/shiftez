"""The Rules page's list where version 2 rules stand beside rules of an older form: every rule once and as it is stored,
no empty row that says Off beside the rule of its name, and nothing of a single rota's rule."""
import json
import uuid
from datetime import date

import pytest
from sqlalchemy import delete, select, update

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.contracts.rule_catalogue import RULE_CATALOGUE, RULE_CATALOGUE_V2, catalogue_entry
from .governance_support import identity, retire_rule
from .test_rule_catalogue_api import propose
from .test_waiting_rule_beside_older_rule import (
    REST_HOURS, STATES, WEEKLY_CAP, activate, databases, number, older_catalogue_rule, refused, version, waiting_rest)

FIRST = {entry['id']: entry for entry in RULE_CATALOGUE}
SECOND = {entry['id']: entry for entry in RULE_CATALOGUE_V2}
LINE_ENTRIES = {'spread_evenly', 'allocation_order', 'absence_closure'}  # listed for a first line once a version 2 rule is in force
REST = ('duty_spacing', 'rest_between_duties')  # the one name both catalogues have


def older_kinds(h):
    """One rule of an older kind for each subject that has one: {entry: rule}."""
    duty, people = h.seed['type'], h.seed['people']
    return {
        'rest_between_duties': {'kind': 'min_rest', 'hours': 8}, 'duties_per_week': {'kind': 'max_duties', 'maximum': 9},
        'hours_per_week': {'kind': 'max_hours', 'hours': 90}, 'keep_off': {'kind': 'restriction', 'weekdays': [6]},
        'not_after': {'kind': 'forbidden_transition', 'from_type_ids': [duty], 'to_type_ids': [duty]},
        'overtime_offers': {'kind': 'allocation_overtime'}, 'people_per_session': {'kind': 'minimum_cover', 'minimum': 1},
        'days_in_a_row': {'kind': 'max_consecutive_days', 'maximum': 9},
        'consecutive_duty_days': {'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [duty], 'maximum': 9},
        'rest_after_duty_run': {'kind': 'rest_after_duty_run', 'assignment_type_ids': [duty], 'run_days': 9, 'hours': 10},
        'weekends_in_a_row': {'kind': 'max_consecutive_weekends', 'maximum': 4}, 'days_off_together': {'kind': 'days_off_run', 'minimum': 2},
        'travel_between_places': {'kind': 'travel_buffer', 'from_location_id': h.seed['locations'][0], 'to_location_id': h.seed['locations'][1], 'minutes': 10},
        'supervision': {'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 9}, 'weekend_shape': {'kind': 'weekend_shape'},
        'shift_order': {'kind': 'shift_succession', 'mode': 'forward', 'type_order': [duty, str(uuid.uuid4())]},
        'together_apart': {'kind': 'together_apart', 'mode': 'apart', 'person_ids': people[:2]},
        'preferences': {'kind': 'allocation_preference', 'priority': 10},
        'allocation_order': {'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10},
        'fair_share': {'kind': 'balance_goal', 'metric': 'duties', 'period': 'rota'}, 'no entry': {'kind': 'spread_evenly', 'maximum_gap': 1}}


# A line only its own version can show: the number the first catalogue lacks, and the measure and period of a limit.
OWN_LINES = {'preferences': {'numbers': {'lead_priority': {'value': 5, 'level': 'medium'}}},
             'workload_limit': {'mode': 'count', 'measure': 'duties', 'period': {'kind': 'calendar_week'}, 'numbers': {'max': {'value': 9, 'level': 'mandatory'}}},
             'duty_spacing': {'numbers': {'min': {'value': REST_HOURS, 'level': 'mandatory'}}}}


def catalogue_rule(entry, second, on=True):
    lines = [{'id': str(uuid.uuid4()), **OWN_LINES[entry]}] if second and entry in OWN_LINES else []
    return {'kind': 'catalogue', 'id': entry, 'on': on, 'settings': {}, 'lines': lines, **({'catalogue_version': 2} if second else {})}


OLDER_STATES = ['none', *STATES, 'waiting', 'one_rota', 'unreadable']
SECOND_STATES = ['none', 'waiting', 'in_force', 'declined', 'retired', 'one_rota']


class Department:
    """Rules written as they are stored, so that each combination needs one write and one read."""

    def __init__(self, h):
        self.h, self.rota = h, h.workspace('Shared synthetic rota')['id']
        h.policy(WEEKLY_CAP)  # the department counts as version 1 throughout
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.Policy).where(m.Policy.kind == 'catalogue').values(status='retired', active=False))  # room for the table's own
            self.planner, self.approver = db.execute(select(m.Policy.created_by, m.Policy.approved_by)).first()

    def row(self, rule, state):
        definition = s.PolicyDefinition.model_validate({'rule': rule, 'severity': 'advisory' if rule['kind'] in ADVISORY else 'mandatory'},
            context={'historical': True}).model_dump(mode='json')
        definition['workspace_id'] = self.rota if state.endswith('one_rota') else None
        if state == 'unreadable':
            definition['rule'] = {'kind': 'synthetic_unknown'}
        dates = STATES.get(state, {})
        waits = state in ('waiting', 'declined', 'waiting for one_rota')
        return m.Policy(department_id=self.h.seed['department_id'], name='Table ' + uuid.uuid4().hex, owner='Department', source='Constructed fixture',
            kind=definition['rule']['kind'], definition=definition, created_by=self.planner, approved_by=None if waits else self.approver,
            status='proposed' if state.startswith('waiting') else 'retired' if state in ('declined', 'retired') else 'active',
            active=state not in ('declined', 'retired') and not (state == 'off' and rule['kind'] != 'catalogue'),
            starts_on=dates.get('starts_on', date(2020, 1, 1)), ends_on=dates.get('ends_on'))

    def hold(self, rules, *, beside=False):
        """Exactly these rules, or these `beside` the ones there: [(entry, version 2?, state, stored id, name)]."""
        with transaction(self.h.app.state.engine, write=True) as db:
            if not beside:
                db.execute(delete(m.Policy).where(m.Policy.name.like('Table %')))
            rows = [self.row(rule, state) for *_, state, rule in rules]
            db.add_all(rows)
            db.flush()
            return [(entry, second, state, row.id, row.name) for (entry, second, state, _), row in zip(rules, rows)]


ADVISORY = {'allocation_overtime', 'allocation_preference', 'days_off_run', 'weekend_shape', 'balance_goal', 'spread_evenly',
            'shift_succession', 'together_apart'}


def rules_of(h, entries, older, second):
    """[(entry, version 2?, state, rule)]: the version 2 rule in its state and the older ones in theirs. One entry holds
    one rule in force and one waiting, so where version 2 has it the older rule is of an older kind."""
    rules, kinds = [], older_kinds(h)
    for entry in entries:
        if second != 'none' and entry in SECOND:
            rules.append((entry, True, second, catalogue_rule(entry, True)))
        if older != 'none' and entry in kinds:
            rules.append((entry, False, older, kinds[entry]))
        if older not in ('none', 'unreadable') and entry in FIRST and (entry not in SECOND or second in ('none', 'declined', 'retired')):
            rules.append((entry, False, older, catalogue_rule(entry, False, on=older != 'off')))
    return rules


def check(h, held, role='approver'):
    """What must be true of the list, whatever rules there are."""
    page, stored = h.get(role, '/api/rules/catalogue'), h.get(role, '/api/catalogues?include=policies')['policies']
    entries = {entry['id']: entry for entry in page['entries']}
    assert len(entries) == len(page['entries'])
    # The page lists the rules of an older kind by themselves (keptRules and olderPending in rule_catalogue.ts).
    others = [row['id'] for row in stored if row['kind'] != 'catalogue' and (row['status'] == 'proposed' or not row['definition'].get('workspace_id'))]
    shown = [(row[key]['id'], entry, key) for entry, row in entries.items() for key in ('rule', 'proposed') if row[key]]
    text = json.dumps({key: value for key, value in page.items() if key != 'source_options'})
    for entry, is_second, state, ident, name in held:
        places = [(at, key) for row, at, key in shown if row == ident]
        if state in ('declined', 'retired', 'one_rota'):
            assert not places and ident not in text and name not in text, (entry, state)
            continue
        own = next(row for row in stored if row['id'] == ident)['definition']['rule']
        if own['kind'] != 'catalogue':
            assert not places and others.count(ident) == 1, (entry, state)
            continue
        assert places == [(entry, 'proposed' if state == 'waiting' else 'rule')], (entry, state, places)
        row = entries[entry]
        fields = catalogue_entry(entry, 2 if is_second else 1)
        assert row['numbers'].keys() == fields['numbers'].keys() and row['line_settings'] == fields['line_settings'], entry
        assert entry == 'team_leads' or row.get('catalogue_version', 1) == (2 if is_second else 1), entry
        if state == 'waiting':
            assert row['proposed']['check']['issues'] == [], entry
        if is_second and entry == 'workload_limit':
            [line] = row[places[0][1]]['definition']['rule']['lines']
            assert (line['mode'], line['measure'], line['period']) == ('count', 'duties', {'kind': 'calendar_week'})
    empty = {entry for entry, row in entries.items() if not (row['rule'] or row['proposed'] or row['also_in_force'])}
    assert not {entries[entry]['name'] for entry in empty} & {row['name'] for entry, row in entries.items() if entry not in empty}
    # Every row of the first catalogue is there, but for that; and none that nobody's rule asks for.
    new = {entry for entry, is_second, state, *_ in held if is_second and state in ('waiting', 'in_force')}
    new |= LINE_ENTRIES if any(is_second and state == 'in_force' and entry != 'team_leads' for entry, is_second, state, *_ in held) else set()
    assert FIRST.keys() - {'rest_between_duties'} <= entries.keys() <= FIRST.keys() | new and new <= entries.keys()
    if not new:
        assert [(entry, row.get('catalogue_version', 1)) for entry, row in entries.items()] == [(entry, 1) for entry in FIRST]


@pytest.mark.parametrize('second', SECOND_STATES)
@databases
def test_every_rule_is_on_the_page_once_and_as_it_is_stored(h, second):
    """Every entry of both catalogues, in every state of an older rule and of a version 2 rule: all entries together, and
    alone where rows act on each other (the shared name, and an entry without any other version 2 rule)."""
    department = Department(h)
    every = [*FIRST, *(entry for entry in SECOND if entry not in FIRST), 'no entry']
    for older in OLDER_STATES:
        for entries in (every, REST):
            check(h, department.hold(rules_of(h, entries, older, second)))
    if second in ('waiting', 'in_force'):
        for entry in SECOND:
            check(h, department.hold(rules_of(h, [entry], 'none', second)))


@pytest.mark.parametrize('visibility', ['shared', 'private'])
@databases
def test_a_rule_of_one_rota_leaves_no_trace_on_the_common_page(h, visibility):
    """No name, no number, no row and no check: the list is the same with it as without it, for whoever may read rules."""
    from apps.api.auth import authenticate
    from apps.api.services.workspace_access import append_access

    identity(h, 'other_coordinator', ['coordinator'])
    readers = ['coordinator', 'other_coordinator', 'approver', 'auditor']
    department = Department(h)
    if visibility == 'private':
        with transaction(h.app.state.engine, write=True) as db:
            actor = authenticate(db, h.client('coordinator').cookies.get('rota_session'), settings=h.settings)
            append_access(db, actor, db.get(m.Workspace, department.rota), 'private', 'sandbox', 'Synthetic private draft')

    def lists():
        return {role: {key: value for key, value in h.get(role, '/api/rules/catalogue').items() if key != 'source_options'} for role in readers}

    kinds = [(entry, False, 'one_rota', rule) for entry, rule in older_kinds(h).items()]
    for around in ('none', 'waiting', 'in_force'):
        for ones in (kinds[:1], kinds, [('duty_alternation', True, 'one_rota', catalogue_rule('duty_alternation', True)),
                                        ('preferences', True, 'waiting for one_rota', catalogue_rule('preferences', True)),
                                        ('days_in_a_row', False, 'waiting for one_rota', catalogue_rule('days_in_a_row', False))]):
            department.hold(rules_of(h, ['duty_spacing'], 'none', around))
            without = lists()
            sentence = refused(h, 'workload_limit')
            held = department.hold(ones, beside=True)
            assert lists() == without
            if visibility == 'private':  # it stands in nobody's way but its owner's, and is not named
                told = h.command('other_coordinator', 'rule.propose', {'catalogue_id': 'workload_limit', 'expected_policy_id': None,
                    'expected_revision': None, 'lines': [], 'reason': 'Synthetic', 'catalogue_version': 2}, status=409)['error']['message']
                assert told == sentence and not any(name in told for *_, name in held)


def listed(h, entry, role='approver'):
    return next((e for e in h.get(role, '/api/rules/catalogue')['entries'] if e['id'] == entry), None)


@pytest.mark.parametrize('entry', ['duty_spacing', 'workload_limit', 'handover_overlap', 'supervision_continuity', 'duty_alternation'])
@databases
def test_a_rule_the_first_catalogue_does_not_know_is_on_the_page_while_it_waits_and_in_force(h, entry):
    """Nobody can review, change or retire what the page does not list."""
    lines = [number(REST_HOURS)] if entry == 'duty_spacing' else []
    waiting = propose(h, entry, lines, catalogue_version=2, on=bool(lines))['record']
    h.policy(WEEKLY_CAP)
    assert version(h) == 1
    found = listed(h, entry)
    assert (found['catalogue_version'], found['proposed']['id'], found['rule']) == (2, waiting['id'], None)
    rule = activate(h, waiting)['record']
    found = listed(h, entry)
    assert (found['catalogue_version'], found['proposed'], found['rule']['id']) == (2, None, rule['id'])


@databases
def test_everything_the_page_offers_for_such_a_rule_works_and_it_leaves_the_list_when_it_is_gone(h):
    def seen():
        found = listed(h, 'duty_spacing')
        return found and (bool(found['proposed']), bool(found['rule']))

    def act(role, kind, row, **more):
        return h.command(role, kind, {'reason': 'Independent review', **more}, row['id'], row['revision'])

    waiting = waiting_rest(h)
    older = h.policy(WEEKLY_CAP)
    assert seen() == (True, False)
    # Declined it leaves the list; put back (Undo) it waits again. The planner's own Withdraw is the same command.
    for role in ('approver', 'coordinator'):
        gone = act(role, 'policy.decline', waiting)['record']
        assert seen() is None
        waiting = act(role, 'policy.restore_proposal', gone)['record']
        assert seen() == (True, False)
    rule = activate(h, waiting)['record']
    assert seen() == (False, True)
    # Changed from the page, beside the older rule.
    changed = propose(h, 'duty_spacing', [number(12)], policy_id=rule['id'], revision=rule['revision'], catalogue_version=2)['record']
    assert seen() == (True, True)
    rule = activate(h, changed)['record']
    # Retiring brings the version before back; retiring that one too takes the entry off the list, Undo brings it back.
    first = retire_rule(h, rule, 'Independent retirement')
    assert seen() == (False, True)
    last = retire_rule(h, first['restored'][0], 'Independent retirement')['record']
    assert seen() is None
    act('approver', 'policy.restore', last)
    assert seen() == (False, True) and version(h) == 1
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, older['id']).status == 'active'
    # Staff read no rules, with such a rule or without.
    h.get('staff', '/api/rules/catalogue', status=403)


@databases
def test_a_declined_rule_leaves_the_list_and_the_older_row_comes_back(h):
    waiting = waiting_rest(h)
    h.policy(WEEKLY_CAP)
    assert listed(h, 'duty_spacing') and not listed(h, 'rest_between_duties')
    h.command('approver', 'policy.decline', {'reason': 'Not needed'}, waiting['id'], waiting['revision'])
    assert not listed(h, 'duty_spacing') and listed(h, 'rest_between_duties')


class Page:
    """An open Rules page: it sends the tag of the list it has, so a tag that misses a change keeps the old list."""

    def __init__(self, h, role):
        self.h, self.client, self.tag, self.body = h, h.client(role), None, None
        assert self.changed()

    def changed(self):
        reply = self.client.get('/api/rules/catalogue', headers={'If-None-Match': self.tag} if self.tag else {})
        assert reply.status_code in (200, 304), reply.text
        if reply.status_code == 200:
            self.tag, self.body = reply.headers['etag'], reply.json()
        return reply.status_code == 200

    def shows(self):
        """Both rest rows and the overlap at handover: missing, empty, waiting or on."""
        rows = {entry['id']: entry for entry in self.body['entries']}
        return tuple('missing' if row is None else 'on' if row['rule'] else 'waiting' if row['proposed'] else 'empty'
                     for row in map(rows.get, ('duty_spacing', 'rest_between_duties', 'handover_overlap')))


@pytest.mark.parametrize('role', ['coordinator', 'approver'])
@databases
def test_an_open_page_follows_every_approval_decline_and_retirement(h, role):
    h.workspace('The stored list belongs to a rota')
    waiting, declined = waiting_rest(h), propose(h, 'handover_overlap', [], catalogue_version=2)['record']
    h.policy(WEEKLY_CAP)
    page = Page(h, role)
    assert page.shows() == ('waiting', 'missing', 'waiting')

    def after(step, *shown):
        done = step()
        assert page.changed() and page.shows() == shown
        assert not page.changed()  # and only then
        assert Page(h, role).body == page.body
        return done

    after(lambda: h.command('approver', 'policy.decline', {'reason': 'Not needed'}, declined['id'], declined['revision']),
          'waiting', 'missing', 'missing')
    rule = after(lambda: activate(h, waiting)['record'], 'on', 'missing', 'missing')
    older = after(lambda: older_catalogue_rule(h, 'rest_between_duties', number(8), 'on'), 'on', 'on', 'missing')
    after(lambda: retire_rule(h, older, 'No longer needed'), 'on', 'missing', 'missing')
    after(lambda: retire_rule(h, rule, 'No longer needed'), 'missing', 'empty', 'missing')


@databases
def test_a_list_stored_before_this_release_is_not_used_again(h, monkeypatch):
    """Nothing in the department changes with a release, so the stored list and an open page's tag must."""
    from apps.api.services import rule_catalogue

    h.workspace('The stored list belongs to a rota')
    waiting_rest(h)
    h.policy(WEEKLY_CAP)
    stamp = rule_catalogue._catalogue_stamp
    with monkeypatch.context() as before:
        before.setattr(rule_catalogue, '_catalogue_stamp', lambda db, actor: ('rules-in-force-v12', *stamp(db, actor)[1:]))
        before.setattr(rule_catalogue, '_mixed_registry', lambda legacy, native, rows, native_ids: legacy)
        page = Page(h, 'approver')
        assert page.shows() == ('missing', 'empty', 'missing')
    assert page.changed() and page.shows() == ('waiting', 'missing', 'missing')


DAMAGED = {'no definition': None, 'empty': {}, 'no rule': {'rule': None}, 'empty rule': {'rule': {}},
           'no kind': {'rule': {'hours': 8}}, 'unknown kind': {'rule': {'kind': 'synthetic_unknown'}},
           'a kind without its fields': {'rule': {'kind': 'block_quota'}}, 'no entry named': {'rule': {'kind': 'catalogue'}},
           'a kind that is no word': {'rule': {'kind': ['min_rest']}}, 'an entry that is no word': {'rule': {'kind': 'catalogue', 'id': {}}}}


@pytest.mark.parametrize('damage', DAMAGED)
def test_a_rule_that_cannot_be_read_changes_no_row(damage):
    from apps.api.services.rule_catalogue import _mixed_registry

    def ids(*rows, native=()):
        return [(entry['id'], entry['catalogue_version'])
                for entry in _mixed_registry(RULE_CATALOGUE, RULE_CATALOGUE_V2, rows, set(native))]

    broken = [{'status': status, 'kind': kind, 'definition': DAMAGED[damage]} for status in ('active', 'proposed') for kind in ('min_rest', 'catalogue')]
    for status in ('active', 'proposed'):
        rest = {'status': status, 'kind': 'catalogue', 'definition': {'rule': {'kind': 'catalogue', 'id': 'duty_spacing', 'catalogue_version': 2}}}
        assert ids(rest, *broken, native=['duty_spacing']) == ids(rest, native=['duty_spacing'])
        assert ('duty_spacing', 2) in ids(rest, native=['duty_spacing'])
    assert ids(*broken) == ids()
