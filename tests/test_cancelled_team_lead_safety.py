"""A session that does not take place never supplies, hides or exceeds a shared team lead."""
import copy
import json

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.snapshots import publication_snapshot
from packages.domain import leadership, rule_map
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.recurrence import inactive
from packages.domain.reports import workload
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from .golden_checks import feasible
from .test_engine_workload_review import policy
from .test_governed_leadership import activate, line, proposal

START, END = '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'
LOW, HIGH = '00000000-0000-4000-8000-00000000000a', 'ffffffff-ffff-4fff-8fff-fffffffffff0'
MISSING, EXCESS = 'This session needs a team lead', 'This session has more team leads than allowed'
STATES = {'cancelled': {'cancelled': True, 'cancellation_reason': 'Synthetic cancellation'},
          'closed': {'closed': True, 'series_state_frozen': True}}
both_orders = pytest.mark.parametrize('first', ['cancelled-first', 'active-first'])


def shared_line(typ, people, **limits):
    row = line(typ, people, continuity='continuous', **limits)
    row['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
    return row


def duty_type(h):
    return h.configure('assignment_types', {'name': 'Synthetic concurrent duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]}})['record']['id']


def with_rule(data, typ, people, **limits):
    data['policies'] = [policy(data, {'kind': 'catalogue', 'id': 'team_leads',
                                      'lines': [shared_line(typ, people, **limits)]})]
    return data


def renamed(data, names):
    """The same rota with chosen session IDs: the ID decides which session reports a shared finding."""
    data = {**data, 'focus_ids': [names.get(sid, sid) for sid in data['focus_ids']]}
    data['shifts'] = [{**row, 'id': names.get(row['id'], row['id']), 'participants': [
        {**p, 'shift_id': names.get(row['id'], row['id'])} for p in row['participants']]} for row in data['shifts']]
    return data


def session(data, sid):
    return next(row for row in data['shifts'] if row['id'] == sid)


def name_lead(data, sid, named=True):
    for participant in session(data, sid)['participants']:
        participant['team_lead'] = named


def end_session(data, sid, state='cancelled'):
    session(data, sid).update(STATES[state])


def pair(h, first='cancelled-first', **limits):
    """Two sessions at the same time, one person each. The first one returned is the one the tests end."""
    lead, other, _ = h.seed['people']
    typ = duty_type(h)
    w = h.shift(h.workspace(), START, END, typ=typ, people=[lead])['workspace']
    w = h.shift(w, START, END, typ=typ, people=[other], service=1)['workspace']
    data = h.snapshot(w)
    ended, active = (next(row['id'] for row in data['shifts'] if row['participants'][0]['person_id'] == pid)
                     for pid in (lead, other))
    ids = (LOW, HIGH) if first == 'cancelled-first' else (HIGH, LOW)
    data = renamed(data, dict(zip((ended, active), ids)))
    return with_rule(data, typ, [lead, other], **limits), *ids


def lead_errors(result):
    return [f for f in finding_observations(result) if f['severity'] == 'error' and f['code'].startswith('LEAD')]


def one_gap(result, sid, duties=None):
    """Exactly one missing lead, on the session that takes place."""
    [gap] = lead_errors(result)
    assert (gap['code'], gap['shift_id'], gap['message']) == ('LEAD_GAP', sid, MISSING)
    assert (gap['detail']['required'], gap['detail']['available']) == (1, 0)
    assert set(gap['detail']['affected_shift_ids']) == (duties or {sid})


@both_orders
@pytest.mark.parametrize('state', STATES)
@pytest.mark.parametrize('led', [True, False], ids=['case-A-led', 'case-B-unled'])
def test_an_ended_session_neither_leads_nor_hides_the_missing_lead(h, first, state, led):
    data, ended, active = pair(h, first)
    if led:
        name_lead(data, ended)
        assert not lead_errors(evaluate(data))
    else:
        one_gap(evaluate(data), min(ended, active), {ended, active})
    end_session(data, ended, state)
    before = copy.deepcopy(data)
    one_gap(evaluate(data), active)
    assert data == before
    # Restoring the session restores the cover it gave.
    session(data, ended).update(cancelled=False, closed=False)
    assert bool(lead_errors(evaluate(data))) is not led


@both_orders
def test_a_cancelled_second_lead_is_never_one_too_many(h, first):
    data, ended, active = pair(h, first, maximum=1)
    name_lead(data, ended)
    name_lead(data, active)
    [excess] = lead_errors(evaluate(data))
    assert (excess['message'], excess['detail']['scheduled']) == (EXCESS, 2)
    end_session(data, ended)
    assert not lead_errors(evaluate(data))


def two_rotas(h, first):
    """Case C: this rota replaces a published one from 5 October. The night that began before stays in force and runs
    into the first morning of this rota."""
    lead, other, third = h.seed['people']
    typ = duty_type(h)
    before = h.shift(h.workspace('Previous rota'), '2026-10-04T22:00:00+02:00', '2026-10-05T09:00:00+02:00',
                     typ=typ, people=[third])
    publication = h.publish(before['workspace'])['publication_id']
    replacement = h.command('coordinator', 'workspace.create', {'name': 'This rota', 'starts_on': '2026-10-05',
        'ends_on': '2026-10-11', 'replaces_publication_id': publication})['workspace']
    after = h.shift(replacement, '2026-10-05T06:00:00+02:00', '2026-10-05T08:00:00+02:00', typ=typ, people=[other])
    data = h.snapshot(after['workspace'])
    night, day = before['shift_id'], after['shift_id']
    assert {row['id'] for row in data['shifts']} >= {night, day} and data['focus_ids'] == [day]
    ids = (LOW, HIGH) if first == 'cancelled-first' else (HIGH, LOW)
    return with_rule(renamed(data, dict(zip((night, day), ids))), typ, [lead, other, third]), *ids


@both_orders
def test_case_c_the_checked_rota_reports_a_gap_it_shares_with_the_previous_rota(h, first):
    data, night, day = two_rotas(h, first)
    one_gap(evaluate(data), day, {night, day})
    name_lead(data, night)
    assert not lead_errors(evaluate(data))
    end_session(data, night)
    one_gap(evaluate(data), day)


def lead_places(scheduler, data):
    """The sessions that take place and have a lead in the applied, valid proposal, once per lead."""
    before = copy.deepcopy(data)
    result = scheduler(data)
    assert data == before
    draft = feasible(data, result)
    return [row['id'] for row in draft['shifts'] if not inactive(row)
            for p in row['participants'] if p.get('team_lead')]


SCHEDULERS = {'cp-sat': lambda data: cp_sat(data, 10, workers=1), 'bounded-greedy': lambda data: greedy(data, 5)}
schedulers = pytest.mark.parametrize('scheduler', SCHEDULERS.values(), ids=SCHEDULERS)


@both_orders
@schedulers
def test_both_schedulers_name_a_lead_on_the_session_that_takes_place(h, first, scheduler):
    data, ended, active = pair(h, first)
    data['generation_options'] = {'mode': 'fill_gaps'}
    name_lead(data, ended)
    end_session(data, ended)
    assert lead_places(scheduler, data) == [active]


@both_orders
@schedulers
def test_both_schedulers_fill_a_gap_shared_with_the_previous_rota(h, first, scheduler):
    data, night, day = two_rotas(h, first)
    data['generation_options'] = {'mode': 'fill_gaps'}
    assert lead_places(scheduler, data) == [day]


def test_lead_lists_turns_and_rule_map_leave_out_a_cancelled_lead(h):
    data, ended, active = pair(h)
    lead = h.seed['people'][0]
    # The same person was to lead both: the real turn must not be lost to the cancelled session.
    session(data, active)['participants'][0]['person_id'] = lead
    name_lead(data, ended)
    end_session(data, ended)
    resolved = {**data, 'policies': active_rules(data)}
    [decision] = leadership.lead_decision_rationale(resolved)
    assert (decision['shift_id'], decision['selected']) == (active, [])
    [rule] = [p for p in resolved['policies'] if p['definition']['rule']['kind'] == 'team_lead_requirement']
    reach = [(row['shift_id'], row['comparison'], row['actual'], row['affected_shift_ids'])
             for row in rule_map._reach_leadership(data, rule, aware(START), aware(END))]
    assert reach == [(active, 'minimum', 0, [active]), (active, 'maximum', 0, [active])]
    leadership.prepare(resolved)
    assert leadership.concurrent_groups(resolved, session(resolved, ended)) == []
    assert leadership.concurrent_peer_participants(resolved, session(resolved, active)) == ()
    assert leadership.concurrent_peer_participants(resolved, session(resolved, ended)) == ()

    name_lead(data, active)
    assert leadership.lead_turn_pairs(data) == {(active, lead)}
    # A closed duty an absence policy keeps in the workload targets is credited as planned: one shared turn.
    assert len(leadership.lead_turn_pairs(data, data['shifts'])) == 1
    report = {**data, 'metric_version': 'scheduled-v2', 'timezone': data['organisation']['timezone'],
              'input_revision': 1, 'availability_revision': 1}
    assert {row['person_id']: row['lead_turns'] for row in workload(report)['rows']} == {lead: 1}


def test_reused_checks_and_amendment_checks_report_from_a_checked_session(h):
    data, unchecked, active = pair(h)
    cache = {}
    one_gap(evaluate(data, session_cache=cache, explain_findings=False), unchecked, {unchecked, active})
    narrowed = {**data, 'focus_ids': [active]}
    reused = evaluate(narrowed, session_cache=cache, explain_findings=False)
    assert reused == evaluate(narrowed, explain_findings=False)
    one_gap(reused, active, {unchecked, active})
    # A run limited to chosen sessions reads the gap from one it may change.
    one_gap(evaluate({**data, 'generation_session_ids': [active]}), active, {unchecked, active})
    # An amendment reads sessions it does not check again. One of them never keeps the gap to itself.
    amended = {**data, '_published_session_checks': {active}, 'person_rule_subjects': set(), 'quota_subjects': set()}
    one_gap(evaluate(amended), active, {unchecked, active})


def test_rule_map_and_check_report_from_the_rota_when_the_selection_reaches_past_it(h):
    data, outside, inside = pair(h)
    # The session outside this rota has the lower ID and is selected, but neither report may be left to it.
    data.update(focus_ids=[inside], generation_session_ids=[outside, inside])
    before = copy.deepcopy(data)
    one_gap(evaluate(data), inside, {outside, inside})
    [rule] = [p for p in active_rules(data) if p['definition']['rule']['kind'] == 'team_lead_requirement']
    rows = rule_map._reach_leadership(data, rule, aware(START), aware(END))
    assert [(row['shift_id'], row['comparison'], row['actual']) for row in rows] == [
        (inside, 'minimum', 0), (inside, 'maximum', 0)]
    assert all(set(row['affected_shift_ids']) == {outside, inside} for row in rows)
    assert data == before


@pytest.mark.parametrize('counted', [True, False], ids=['closure-counted', 'closure-excluded'])
def test_bounded_greedy_counts_the_lead_turns_of_a_closure_kept_in_the_targets(h, counted):
    first, second = sorted(h.seed['people'][:2])
    typ = duty_type(h)
    w = h.shift(h.workspace(), '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00', typ=typ,
                people=[first])['workspace']
    created = h.shift(w, START, END, typ=typ, people=[first, second])
    data, active = h.snapshot(created['workspace']), created['shift_id']
    closed = next(row['id'] for row in data['shifts'] if row['id'] != active)
    name_lead(data, closed)
    end_session(data, closed)
    with_rule(data, typ, [first, second])
    closure = policy(data, {'kind': 'absence_closure', 'exclude_from_workload_targets': not counted})
    closure['id'] = '00000000-0000-4000-8000-000000000096'
    data['policies'].append(closure)
    data['generation_options'] = {'mode': 'fill_gaps'}
    before = copy.deepcopy(data)
    result = greedy(data, 5)
    assert data == before and 'required_cover_repair' not in result
    # Both may lead. The earlier turn passes the lead on only while the policy keeps the closed session in the count.
    [named] = [p['person_id'] for p in session(feasible(data, result), active)['participants'] if p.get('team_lead')]
    assert named == (second if counted else first)


def test_a_partial_check_never_leaves_the_gap_to_a_session_outside_it(h):
    data, outside, inside = pair(h)
    # A swap checks chosen sessions only and names them, though the whole rota stays in focus.
    partial = {'shifts': {inside}, 'people': set(), 'coverage_focus': {inside}}
    one_gap({'findings': evaluate({**data, '_partial': partial, 'quota_subjects': set()})['session_findings']},
            inside, {outside, inside})


def test_a_solver_draft_minimises_a_gap_it_shares_with_a_session_outside_the_rota(h):
    data, night, day = two_rotas(h, 'cancelled-first')
    data['generation_options'] = {'mode': 'fill_gaps'}
    # A draft may keep open places. This one it can fill, so it must be charged to the session of this rota.
    draft = cp_sat(data, 10, workers=1, diagnostic_proposal=True)
    assert [row['shift_id'] for row in draft['additions'] if row['participant'].get('team_lead')] == [day]


NIGHT, EARLY, LATE = '2026-10-05T22:00:00+02:00', '2026-10-06T03:00:00+02:00', '2026-10-06T06:00:00+02:00'
MIDNIGHT = '2026-10-06T00:00:00+02:00'
with_cancelled = pytest.mark.parametrize('cancelled', [False, True], ids=['two-sessions', 'and-a-cancelled-one'])


def night_rota(h, typ, *, cancelled, led=True):
    """22:00-03:00 with a lead and 22:00-06:00 without: nobody leads from 03:00. The cancelled session ends at 03:00."""
    lead, other, third = h.seed['people']
    seat = {'person_id': lead, 'start': NIGHT, 'end': EARLY, 'team_lead': led}
    short = h.shift(h.workspace(), NIGHT, EARLY, typ=typ, people=[seat])
    long = h.shift(short['workspace'], NIGHT, LATE, typ=typ, people=[other], service=1)
    w, ids = long['workspace'], [short['shift_id'], long['shift_id']]
    if cancelled:
        extra = h.shift(w, MIDNIGHT, EARLY, typ=typ, people=[third], location=1)
        w = act(h, extra['workspace'], extra['shift_id'], 'cancel')
    return w, *ids


@with_cancelled
def test_a_night_is_cut_where_its_last_lead_leaves_after_midnight(h, cancelled):
    typ = duty_type(h)
    w, _, long = night_rota(h, typ, cancelled=cancelled)
    data = with_rule(h.snapshot(w), typ, h.seed['people'][:2])
    [gap] = lead_errors(evaluate(data))
    assert (gap['message'], gap['shift_id'], aware(gap['start']), aware(gap['end'])) == (
        MISSING, long, aware(EARLY), aware(LATE))
    assert gap['detail']['affected_shift_ids'] == [long]


@with_cancelled
@schedulers
def test_both_schedulers_lead_a_whole_night(h, scheduler, cancelled):
    typ = duty_type(h)
    w, _, long = night_rota(h, typ, cancelled=cancelled, led=False)
    data = with_rule(h.snapshot(w), typ, h.seed['people'][:2], maximum=None)
    data['generation_options'] = {'mode': 'fill_gaps'}
    assert long in lead_places(scheduler, data)


@with_cancelled
def test_a_night_without_a_lead_after_midnight_is_not_published(h, cancelled):
    typ = duty_type(h)
    activate(h, proposal(h, [shared_line(typ, h.seed['people'][:2])]))
    w, _, long = night_rota(h, typ, cancelled=cancelled)
    w, result = checked(h, w)
    [gap] = lead_errors(result)
    assert (gap['shift_id'], aware(gap['start'])) == (long, aware(EARLY))
    assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def beside_extra_cover(h, first, *, seated=False):
    """An ordinary session without a lead and an extra-cover session nobody has to take, at the same time."""
    data, extra, ordinary = pair(h, first)
    row = session(data, extra)
    row['type_snapshot'] = copy.deepcopy(row['type_snapshot'])
    row['type_snapshot']['definition']['extra_cover'] = True
    if not seated:
        row['participants'] = []
    return data, extra, ordinary


@both_orders
def test_an_empty_extra_cover_session_never_makes_a_missing_lead_advice(h, first):
    data, extra, ordinary = beside_extra_cover(h, first)
    reporter = min(extra, ordinary)
    one_gap(evaluate(data), reporter, {extra, ordinary})
    # A run may be limited to the extra session: it reads the same must.
    one_gap(evaluate({**data, 'generation_session_ids': [extra]}), extra, {extra, ordinary})
    # Nobody has to come once the ordinary session is cancelled: the lead of the empty session is advice again.
    end_session(data, ordinary)
    result = evaluate(data)
    assert not lead_errors(result)
    assert [f['severity'] for f in finding_observations(result) if f['code'] == 'LEAD_GAP'] == ['warning']


def test_an_extra_cover_session_somebody_took_needs_its_lead(h):
    data, extra, ordinary = beside_extra_cover(h, 'cancelled-first', seated=True)
    end_session(data, ordinary)
    one_gap(evaluate(data), extra)


@both_orders
def test_the_basic_scheduler_counts_turns_once_beside_a_counted_closure(h, first, monkeypatch):
    """A closure in the count costs no further count of the whole rota, and shares the turn of its group."""
    data, closed, active = pair(h, first)
    person = h.seed['people'][1]
    session(data, closed)['participants'][0]['person_id'] = person
    name_lead(data, closed)
    end_session(data, closed)
    closure = policy(data, {'kind': 'absence_closure', 'exclude_from_workload_targets': False})
    closure['id'] = '00000000-0000-4000-8000-000000000096'
    data['generation_options'] = {'mode': 'fill_gaps'}
    calls, original = [], leadership.lead_turn_pairs

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(leadership, 'lead_turn_pairs', counted)
    assert lead_places(SCHEDULERS['bounded-greedy'], data) == [active]
    excluded = len(calls)
    calls.clear()
    data['policies'].append(closure)
    assert lead_places(SCHEDULERS['bounded-greedy'], data) == [active]
    assert len(calls) == excluded


@pytest.mark.parametrize('governed', [True, False], ids=['their-goal', 'goal-of-somebody-else'])
def test_a_new_lead_takes_over_the_turn_it_displaces(h, governed):
    """One person covers half of each of two sessions at the same time and leads the second. Naming them on the first
    moves their one shared turn there. The next day shows the count: it is a tie, not one turn more. Their goal
    compares earlier turns; for people outside every such goal the running number of turns decides."""
    lead, other = sorted(h.seed['people'][:2])
    third = h.seed['people'][2]
    typ = h.configure('assignment_types', {'name': 'Synthetic shared duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 3}]}})['record']['id']
    made = [h.shift(h.workspace(), '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00', typ=typ, people=[other])]
    for start, end, people, service in ((START, END, [lead], 0), (START, END, [lead], 1), (
            '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', [lead, other], 0)):
        made.append(h.shift(made[-1]['workspace'], start, end, typ=typ, people=people if service == 0 else [], service=service))
    data = h.snapshot(made[-1]['workspace'])
    before, first, second, after = (row['shift_id'] for row in made)
    data = renamed(data, {first: LOW, second: HIGH})
    data['shifts'].sort(key=lambda row: (aware(row['start']), row['id']))
    half = '2026-10-05T10:00:00+02:00'
    [seat] = session(data, LOW)['participants']
    session(data, HIGH)['participants'] = [{**seat, 'id': 'second-half', 'shift_id': HIGH, 'start': half, 'team_lead': True}]
    seat['end'] = half
    name_lead(data, before)
    with_rule(data, typ, [lead, other], maximum=None)
    goal = policy(data, {'kind': 'balance_goal', 'metric': 'lead_turns', 'aim': 'least_used_lead',
                         'tolerance_percent': 0, 'tolerance_units': 0}, {} if governed else {'person_id': third}, severity='advisory')
    goal['id'] = '00000000-0000-4000-8000-000000000097'
    data['policies'].append(goal)
    data['generation_options'] = {'mode': 'fill_gaps'}
    result = greedy(data, 5)
    assert 'required_cover_repair' not in result
    named = [(row['shift_id'], row['participant']['person_id']) for row in result['additions'] if row['participant'].get('team_lead')]
    assert named == [(LOW, lead), (after, lead)]


def governed_pair(h):
    """An approved shared rule and a draft whose first session holds the only lead."""
    lead, other, _ = h.seed['people']
    typ = duty_type(h)
    activate(h, proposal(h, [shared_line(typ, [lead, other])]))
    seat = {'person_id': lead, 'start': START, 'end': END, 'team_lead': True}
    created = h.shift(h.workspace(), START, END, typ=typ, people=[seat])
    second = h.shift(created['workspace'], START, END, typ=typ, people=[other], service=1)
    return second['workspace'], created['shift_id'], second['shift_id']


def act(h, w, sid, action):
    return h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [sid], 'action': action,
        'reason': 'Synthetic change of plan'}, revision=w['revision'])['workspace']


def checked(h, w):
    w = h.lifecycle(w, 'validate')['workspace']
    return w, h.detail(w)['workspace']['validation']


def test_cancel_exposes_the_missing_lead_and_reopen_restores_it(h):
    w, led, active = governed_pair(h)
    w, result = checked(h, w)
    assert not lead_errors(result)
    w, result = checked(h, act(h, w, led, 'cancel'))
    one_gap(result, active)
    assert {row['shift_id']: row['status'] for row in result['coverage']} == {led: 'cancelled', active: 'gap'}
    assert MISSING in json.dumps(h.get('coordinator', f'/api/workspaces/{w["id"]}/fix-list'))
    assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    w, result = checked(h, act(h, w, led, 'reopen'))
    assert not lead_errors(result)
    h.publish(w)


def test_cancelling_a_published_led_session_blocks_the_amendment(h):
    w, _, _ = governed_pair(h)
    publication = h.publish(w)['publication_id']
    amendment = h.workspace('Amendment', base=publication)
    copies = {row['participants'][0]['person_id']: row['id'] for row in h.detail(amendment)['shifts']}
    led, active = (copies[pid] for pid in h.seed['people'][:2])
    amendment, result = checked(h, act(h, amendment, led, 'cancel'))
    one_gap(result, active)
    assert h.lifecycle(amendment, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_published_rota_with_a_cancelled_lead_operational_check_and_cover_alert(h):
    """Such a rota can only have been issued before this check existed: publication refuses it now."""
    from apps.api.services.published_cover_alerts import short_duties
    w, led, active = governed_pair(h)
    w, _ = checked(h, act(h, w, led, 'cancel'))
    with transaction(h.app.state.engine, write=True) as db:
        stored = db.get(m.Workspace, w['id'])
        snapshot = publication_snapshot(db, stored, evaluation=stored.validation)
        stored.status = 'published'
        publication = m.Publication(workspace_id=stored.id, department_id=stored.department_id, sequence=1,
            starts_on=stored.starts_on, ends_on=stored.ends_on, current=True, snapshot=snapshot,
            published_by=h.seed['identities']['coordinator'], validation=stored.validation, fingerprint='0' * 64)
        db.add(publication)
        db.flush()
        publication_id = publication.id
    path = f'/api/publications/{publication_id}/coverage'
    operational = h.get('coordinator', path)['evaluation']
    one_gap(operational, active)
    assert not operational['valid']

    def alerts():
        with transaction(h.app.state.engine) as db:
            duties = [db.get(m.Shift, sid) for sid in (led, active)]
            return set(short_duties(db, db.get(m.Workspace, w['id']), duties))
    # The cover alert speaks of the minimum number of people only. A missing lead alone sends none, whatever the
    # line counts; the operational check above is what names it.
    assert alerts() == set()
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][1], 'kind': 'actual_absence',
        'start': START, 'end': END, 'private_reason': 'Synthetic absence'})
    assert alerts() == {active}
