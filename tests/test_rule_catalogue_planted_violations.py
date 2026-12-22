"""Every rule of the catalogue finds a violation planted on purpose and stays silent on a rota that complies.

Each case saves its line through the real commands, reads it back unchanged, then checks small rotas; a numeric rule is
checked at its limit and past it. The planted rota differs from a compliant one only in the thing the rule counts.
"""
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, timedelta

import pytest

from packages.contracts.rule_catalogue import RULE_CATALOGUE_V2
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import place
from tests.test_rule_catalogue_api import approve, line, propose

ZONE = '+02:00'
FIRST, LAST = date(2026, 10, 4), date(2026, 10, 18)  # two weeks from a Sunday, the first day of the seeded week


@dataclass
class Case:
    entry: str
    numbers: dict
    # name -> (day of October, start, end[, duty type, room]); a later end wraps to the next day
    sessions: dict
    # what the rota holds -> does it break the rule? Each rota: {session: [people]}, a person being 'a' or ('a', fields)
    rotas: list
    code: str
    severity: str = 'error'
    settings: object = None
    more: dict = field(default_factory=dict)
    who: object = None
    where: object = None


def number(value=None, level='mandatory'):
    return {'value': value, 'level': level}


def people(world, *names):
    return {'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [world[name] for name in names]}]}


def duty(world, *names):
    return {'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [world[name] for name in names]}]}


AM, PM, NIGHT = ('08:00', '12:00'), ('13:00', '17:00'), ('20:00', '08:00')
LEAD = {'team_lead': True}
SUPERVISOR = {'participation': 'supervisor'}


def under(name):
    return lambda world: {'participation': 'trainee', 'supervisor_person_id': world[name]}


def days(*numbers, clock=AM, **more):
    return {f'd{n}': (n, *clock, *more.values()) for n in numbers}


def working(*numbers, who='a'):
    return {f'd{n}': [who] for n in numbers}


WEEKLY = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}
CASES = {
    'one team lead': Case('team_leads', {'min': number(1), 'max': number(1)}, {'s': (5, *AM)}, [
        ({'s': [('a', LEAD), 'b']}, False), ({'s': ['a', 'b']}, True), ({'s': [('a', LEAD), ('b', LEAD)]}, True)], 'LEAD_GAP',
        where=lambda w: duty(w, 'early')),
    'handover minutes': Case('handover_overlap', {'min': number(30)}, {
        'short': (5, '08:00', '12:29'), 'exact': (5, '08:00', '12:30'), 'long': (5, '08:00', '12:31'), 'next': (5, '12:00', '16:00', 'late')}, [
        ({'exact': ['a'], 'next': ['b']}, False), ({'long': ['a'], 'next': ['b']}, False), ({'short': ['a'], 'next': ['b']}, True)],
        'HANDOVER_OVERLAP', settings=lambda w: {'handover_overlap': {'service_id': w['clinic'], 'from_type_id': w['early'],
            'from_start': '08:00', 'to_type_id': w['late'], 'to_start': '12:00'}}),
    'fewest people': Case('people_per_session', {'min': number(2)}, {'s': (5, *AM)}, [
        ({'s': ['a', 'b']}, False), ({'s': ['a', 'b', 'c']}, False), ({'s': ['a']}, True)], 'SCOPED_COVERAGE_GAP'),
    'most people': Case('people_per_session', {'max': number(2)}, {'s': (5, *AM)}, [
        ({'s': ['a', 'b']}, False), ({'s': ['a']}, False), ({'s': ['a', 'b', 'c']}, True)], 'SCOPED_PARTICIPANT_LIMIT'),
    'nobody (zero)': Case('people_per_session', {'max': number(0)}, {'s': (5, *AM)}, [
        ({'s': ['b']}, False), ({'s': ['a', 'b']}, True)], 'SCOPED_PARTICIPANT_LIMIT', who=lambda w: people(w, 'a')),
    'exactly two people': Case('people_per_session', {'min': number(2), 'max': number(2)}, {'s': (5, *AM)}, [
        ({'s': ['a', 'b']}, False), ({'s': ['a']}, True)], 'SCOPED_COVERAGE_GAP'),
    'staffing target': Case('people_per_session', {'target': number(2, 'medium')}, {'s': (5, *AM)}, [
        ({'s': ['a', 'b']}, False), ({'s': ['a']}, True)], 'SCOPED_COVERAGE_GAP', 'warning'),
    'trainees per supervisor': Case('supervision', {'max': number(1)}, {'s': (5, *AM, 'taught')}, [
        ({'s': [('a', SUPERVISOR), ('d', under('a'))]}, False),
        ({'s': [('a', SUPERVISOR), ('d', under('a')), ('e', under('a'))]}, True)], 'SUPERVISOR_SCOPED_CAPACITY'),
    'even spread': Case('spread_evenly', {'max': number(1)}, {'s': (5, *AM, 'taught')}, [
        ({'s': [('a', SUPERVISOR), ('b', SUPERVISOR), ('d', under('a')), ('e', under('b'))]}, False),
        ({'s': [('a', SUPERVISOR), ('b', SUPERVISOR), ('d', under('a'))]}, False),
        ({'s': [('a', SUPERVISOR), ('b', SUPERVISOR), ('d', under('a')), ('e', under('a'))]}, True)], 'SUPERVISION_LEVEL'),
    'duties each week': Case('workload_limit', {'max': number(2)}, days(5, 6, 7, 12), [
        (working(5, 6), False), (working(5), False), (working(6, 7, 12), False), (working(5, 6, 7), True)], 'MAX_DUTIES', more=WEEKLY),
    'no duties at all (zero)': Case('workload_limit', {'max': number(0)}, days(5), [
        (working(5, who='b'), False), (working(5), True)], 'MAX_DUTIES', more=WEEKLY, who=lambda w: people(w, 'a')),
    'fewest duties each week': Case('workload_limit', {'min': number(2)}, days(5, 6, 7, 12, 13), [
        (working(5, 6, 12, 13), False), (working(5, 6, 7, 12, 13), False), (working(5, 12, 13), True)], 'QUOTA_BELOW_MINIMUM',
        more={'measure': 'duties', 'period': {'kind': 'calendar_week', 'starts_on': '2026-10-04', 'ends_on': '2026-10-18'}},
        who=lambda w: people(w, 'a')),
    'hours each day': Case('workload_limit', {'max': number(8)}, {'am': (5, *AM), 'pm': (5, *PM), 'eve': (5, '18:00', '18:30')}, [
        ({'am': ['a'], 'pm': ['a']}, False), ({'am': ['a'], 'pm': ['a'], 'eve': ['a']}, True)], 'MAX_HOURS',
        more={'measure': 'scheduled_hours', 'period': {'kind': 'day'}}),
    'no duties overnight': Case('workload_limit', {'apply': number()}, {
        'late': (5, '16:00', '22:00'), 'over': (5, '16:00', '22:30'), 'early': (6, '06:00', '10:00'), 'before': (6, '05:30', '10:00')}, [
        ({'late': ['a'], 'early': ['a']}, False), ({'over': ['b']}, False), ({'over': ['a']}, True), ({'before': ['a']}, True)],
        'RESTRICTION', more={'mode': 'no_duties', 'start_time': '22:00', 'end_time': '06:00'}, who=lambda w: people(w, 'a')),
    'most days in a row': Case('days_in_a_row', {'max': number(2)}, days(5, 6, 7), [
        (working(5, 6), False), (working(5, 7), False), (working(5, 6, 7), True)], 'CONSECUTIVE_DAYS'),
    'fewest days in a row': Case('days_in_a_row', {'min': number(2, 'medium')}, days(5, 6, 7), [
        (working(5, 6), False), (working(5, 6, 7), False), (working(5, 7), True)], 'RUN_TOO_SHORT', 'warning'),
    'days off together': Case('days_off_together', {'min': number(2, 'medium')}, days(5, 7, 8, 9), [
        (working(5, 8), False), (working(5, 9), False), (working(5, 7), True)], 'DAYS_OFF_SHORT', 'warning'),
    'weekends in a row': Case('weekends_in_a_row', {'max': number(1)}, days(9, 10, 12, 16), [
        (working(9, 10), False), (working(9, 12), False), (working(10, 16), True)], 'CONSECUTIVE_WEEKENDS'),
    'whole weekends': Case('weekend_shape', {'apply': number(level='medium')}, days(8, 9, 10), [
        (working(9, 10), False), (working(8), False), (working(9), True)], 'WEEKEND_SPLIT', 'warning'),
    'early before late': Case('shift_order', {'apply': number(level='medium')}, {
        'late': (5, *PM, 'late'), 'early': (6, *AM), 'later': (6, *PM, 'late'), 'first': (5, *AM)}, [
        ({'first': ['a'], 'later': ['a']}, False), ({'late': ['a'], 'later': ['a']}, False), ({'late': ['a'], 'early': ['a']}, True)],
        'SHIFT_ORDER', 'warning', lambda w: {'shift_succession': {'type_order': [w['early'], w['late']]}}),
    'hours of rest': Case('duty_spacing', {'min': number(11)}, {
        'eve': (5, '14:00', '21:00'), 'short': (6, '07:59', '12:00'), 'exact': (6, '08:00', '12:00'), 'long': (6, '08:01', '12:00')}, [
        ({'eve': ['a'], 'exact': ['a']}, False), ({'eve': ['a'], 'long': ['a']}, False), ({'eve': ['a'], 'short': ['b']}, False),
        ({'eve': ['a'], 'short': ['a']}, True)], 'MIN_REST'),
    'not the next day': Case('duty_spacing', {'apply': number()}, {
        'night': (5, *NIGHT, 'night'), 'next': (6, '18:00', '20:00'), 'after': (7, *AM)}, [
        ({'night': ['a'], 'after': ['a']}, False), ({'night': ['a'], 'next': ['b']}, False), ({'night': ['a'], 'next': ['a']}, True)],
        'FORBIDDEN_TRANSITION', settings=lambda w: {'forbidden_transition': {'from_type_ids': [w['night']], 'to_type_ids': [w['early']]}}),
    'not within two days': Case('duty_spacing', {'apply': number(level='medium')}, {
        'late': (5, *PM, 'late'), 'second': (7, *AM), 'third': (8, *AM)}, [
        ({'late': ['a'], 'third': ['a']}, False), ({'late': ['a'], 'second': ['a']}, True)], 'SHIFT_SUCCESSION', 'warning',
        lambda w: {'shift_succession': {'from_type_ids': [w['late']], 'to_type_ids': [w['early']], 'within_days': 2}}),
    'nights in a row': Case('consecutive_duty_days', {'max': number(2)}, {f'n{n}': (n, *NIGHT, 'night') for n in (5, 6, 7)}, [
        ({'n5': ['a'], 'n6': ['a']}, False), ({'n5': ['a'], 'n7': ['a']}, False), ({'n5': ['a'], 'n6': ['a'], 'n7': ['a']}, True)],
        'CONSECUTIVE_DUTY_DAYS', settings=lambda w: {'max_consecutive_duty_days': {'assignment_type_ids': [w['night']]}}),
    'rest after two nights': Case('rest_after_duty_run', {'min': number(24)}, {
        'n5': (5, *NIGHT, 'night'), 'n6': (6, *NIGHT, 'night'), 'short': (8, '07:59', '12:00'), 'exact': (8, '08:00', '12:00')}, [
        ({'n5': ['a'], 'n6': ['a'], 'exact': ['a']}, False), ({'n6': ['a'], 'short': ['a']}, False),
        ({'n5': ['a'], 'n6': ['a'], 'short': ['a']}, True)], 'REST_AFTER_DUTY_RUN',
        settings=lambda w: {'rest_after_duty_run': {'assignment_type_ids': [w['night']], 'run_days': 2}}),
    'days off after a series': Case('rest_after_series', {'apply': number(level='medium')}, {
        'n5': (5, *NIGHT, 'night'), 'n6': (6, *NIGHT, 'night'), 'second': (8, *AM), 'third': (9, *AM)}, [
        ({'n5': ['a'], 'n6': ['a'], 'third': ['a']}, False), ({'n6': ['a'], 'second': ['a']}, False),
        ({'n5': ['a'], 'n6': ['a'], 'second': ['a']}, True)], 'REST_AFTER_SERIES', 'warning',
        lambda w: {'shift_succession': {'from_type_ids': [w['night']], 'series_length': 2, 'rest_days': 2}}),
    'travel time': Case('travel_between_places', {'min': number(30)}, {
        'here': (5, *AM), 'short': (5, '12:29', '16:00', 'early', 'south'), 'exact': (5, '12:30', '16:00', 'early', 'south'),
        'same': (5, '12:05', '16:00')}, [
        ({'here': ['a'], 'exact': ['a']}, False), ({'here': ['a'], 'same': ['a']}, False), ({'here': ['a'], 'short': ['a']}, True)],
        'TRAVEL_BUFFER', settings=lambda w: {'travel_buffer': {'from_location_id': w['north'], 'to_location_id': w['south']}}),
    'keep apart': Case('together_apart', {'apply': number(level='medium')}, {'am': (5, *AM), 'pm': (5, *PM), 'next': (6, *AM)}, [
        ({'am': ['a'], 'next': ['b']}, False), ({'am': ['a', 'c']}, False), ({'am': ['a'], 'pm': ['b']}, True)], 'WORK_APART', 'warning',
        lambda w: {'together_apart': {'mode': 'apart', 'person_ids': [w['a'], w['b']]}}),
    'keep together': Case('together_apart', {'apply': number(level='medium')}, {'am': (5, *AM), 'pm': (5, *PM)}, [
        ({'am': ['a'], 'pm': ['b']}, False), ({'am': ['a']}, True)], 'WORK_TOGETHER', 'warning',
        lambda w: {'together_apart': {'mode': 'together', 'person_ids': [w['a'], w['b']]}}),
    'taking turns': Case('duty_alternation', {'apply': number(level='medium')}, days(5, 6, 7), [
        ({'d5': ['a'], 'd6': ['b'], 'd7': ['a']}, False), ({'d5': ['a'], 'd6': ['a'], 'd7': ['a']}, True)], 'DUTY_ALTERNATION_ORDER', 'warning',
        lambda w: {'duty_alternation': {'alternation_unit': 'day'}}, who=lambda w: people(w, 'a', 'b')),
    'a companion for one person': Case('companion_cover', {'min': number(1)}, {'s': (5, *AM)}, [
        ({'s': ['a', 'b']}, False), ({'s': ['c']}, False), ({'s': ['a']}, True)], 'SCOPED_COVERAGE_GAP',
        settings=lambda w: {'minimum_cover': {'when_person_ids': [w['a']]}}, who=lambda w: people(w, 'b', 'c')),
    'a fair share': Case('fair_share', {'target': number(2, 'medium')}, days(5, 6, 7, 8), [
        ({'d5': ['a'], 'd6': ['a'], 'd7': ['b'], 'd8': ['b']}, False), ({'d5': ['a'], 'd6': ['a'], 'd7': ['a'], 'd8': ['a']}, True)],
        'BALANCE_GOAL', 'warning', lambda w: {'balance_goal': {'metric': 'duties', 'aim': 'target', 'period': 'rota',
            'tolerance_percent': 0, 'tolerance_units': 0}}, who=lambda w: people(w, 'a', 'b')),
}

# These rules place or permit work, or need a history of rotations; existing tests already show what each one does.
OTHER_EVIDENCE = {
    'allocation_order': 'test_golden_scenarios.py::test_golden_scenario[A-MANDATORY-ORDER-01]',
    'preferences': 'test_golden_scenarios.py::test_golden_scenario[A-PREF-01]',
    'supervision_continuity': 'test_golden_scenarios.py::test_golden_scenario[A-SUPERVISION-CONTINUITY-01]',
    'absence_closure': 'test_absence_closure_automation.py::test_allow_closure_false_blocks_manual_cancel_and_marks_proposal_non_closable',
}


REASON = 'Synthetic rule acceptance fixture'


def saved(h, items, **payload):
    """One bulk command; its results in order, every item saved."""
    reply = h.command('admin' if 'item_kind' in payload else 'coordinator', 'bulk.apply', {'items': items, 'reason': REASON, **payload},
                      hydrate_validation=False)
    assert {item['result'] for item in reply['items']} == {'changed'}, reply['items']
    return [item['results'][0] for item in reply['items']]


@pytest.fixture
def world(h):
    """The seeded department plus two learners and four duty types; sessions need nobody by themselves."""
    made = dict(zip('abc', h.seed['people']), north=h.seed['locations'][0], south=h.seed['locations'][1],
                clinic=h.seed['services'][0])
    nobody = {'requirements': [{'minimum': 0}], 'maximum_duration_minutes': 960}
    taught = {**nobody, 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                                        'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': None}}
    values = [('d', 'people', {'display_name': 'Synthetic learner d (test)', 'is_test': True}),
              ('e', 'people', {'display_name': 'Synthetic learner e (test)', 'is_test': True})] + [
        (name, 'assignment_types', {'name': f'Synthetic {name} duty', 'starts_on': '2020-01-01', 'definition': definition})
        for name, definition in (('early', nobody), ('late', nobody), ('night', nobody), ('taught', taught))]
    rows = saved(h, [{'payload': {'catalogue': kind, 'value': value, 'reason': REASON}} for _, kind, value in values],
                 item_kind='catalogue.create')
    made.update({name: row['record']['id'] for (name, _, _), row in zip(values, rows, strict=True)})
    learners = {'person_ids': [made['d'], made['e']], 'starts_on': '2020-01-01', 'reason': REASON}
    h.command('admin', 'membership.bulk_create', {**learners, 'category_id': h.seed['trainee_category']})
    h.command('credentialer', 'eligibility.bulk_create', {**learners, 'service_ids': [h.seed['services'][0]]})
    return made


def activated(h, world, case):
    """The case's line, saved and approved through the commands and read back exactly as sent."""
    sent = line(numbers=case.numbers, **case.more, **{name: build(world) for name, build in (
        ('who', case.who), ('where', case.where), ('settings', case.settings)) if build})
    record = approve(h, propose(h, case.entry, [sent], catalogue_version=2)['record'])
    entry = next(e for e in h.get('coordinator', '/api/rules/catalogue?version=2')['entries'] if e['id'] == case.entry)
    stored = next(row for row in entry['rule']['definition']['rule']['lines'] if row['id'] == sent['id'])
    assert record['status'] == 'active' and entry['rule']['id'] == record['id']
    assert stored['numbers'] == sent['numbers']
    for name in ('start_time', 'end_time', 'weekdays'):
        assert stored[name] == sent.get(name, stored[name])
    for name in ('who', 'where'):
        assert [(c['field'], c['op'], c['values']) for c in (stored[name] or {'conditions': []})['conditions']] == [
            (c['field'], c['op'], c['values']) for c in (sent.get(name) or {'conditions': []})['conditions']]
    for kind, values in (sent.get('settings') or {}).items():
        assert values.items() <= stored['settings'][kind].items()
    return record


def build_sessions(h, world, sessions):
    """All the case's sessions in one empty draft; returns its snapshot and the session ids."""
    draft, items = h.workspace(start=FIRST.isoformat(), end=LAST.isoformat()), []
    for day, start, end, *rest in sessions.values():
        kind, room = [*rest, *('early', 'north')[len(rest):]]
        begins = date(2026, 10, day)
        ends = begins + timedelta(days=end <= start)
        items.append({'item_kind': 'shift.create', 'target_id': draft['id'], 'expected_revision': draft['revision'], 'payload': {
            'workspace_id': draft['id'], 'assignment_type_id': world[kind], 'location_id': world[room], 'service_ids': [world['clinic']],
            'attributes': {}, 'participants': [], 'start': f'{begins}T{start}:00{ZONE}', 'end': f'{ends}T{end}:00{ZONE}'}})
    ids = dict(zip(sessions, (row['shift_id'] for row in saved(h, items)), strict=True))
    return h.snapshot(draft), ids


def rota(world, data, ids, seats):
    """The snapshot holding only these sessions, with these people in them."""
    data = deepcopy(data)
    kept = {ids[name] for name in seats}
    data['shifts'] = [row for row in data['shifts'] if row['id'] in kept]
    data['focus_ids'] = [ident for ident in data['focus_ids'] if ident in kept]
    for name, seated in seats.items():
        place(data, ids[name], [{'person_id': world[person], **(more(world) if callable(more) else more)} for person, more in (
            seat if isinstance(seat, tuple) else (seat, {}) for seat in seated)])
    return data


def breaches(data, policy_id):
    return [row for row in finding_observations(evaluate(data)) if row.get('rule_id') == policy_id]


def test_every_catalogue_entry_is_planted():
    assert {case.entry for case in CASES.values()} | set(OTHER_EVIDENCE) == {entry['id'] for entry in RULE_CATALOGUE_V2}


@pytest.mark.parametrize('name', CASES)
def test_a_planted_violation_is_found_and_a_compliant_rota_is_accepted(h, world, name):
    case = CASES[name]
    record = activated(h, world, case)
    data, ids = build_sessions(h, world, case.sessions)
    assert any(broken for _, broken in case.rotas) and not all(broken for _, broken in case.rotas)
    for seats, broken in case.rotas:
        planted = rota(world, data, ids, seats)
        assert sum(len(row['participants']) for row in planted['shifts']) == sum(map(len, seats.values()))
        found = breaches(planted, record['id'])
        if not broken:
            assert not found, (name, seats, found)
            continue
        assert (case.code, case.severity) in {(row['code'], row['severity']) for row in found}, (name, seats, found)
        assert all(row['severity'] == case.severity for row in found), (name, seats, found)
        # Only this rule objects: with it gone the same rota has no finding of this kind from it.
        planted['policies'] = [policy for policy in planted['policies'] if policy['id'] != record['id']]
        assert not breaches(planted, record['id'])
