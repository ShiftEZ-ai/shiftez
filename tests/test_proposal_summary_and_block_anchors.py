"""Proposal change counts, preview/apply parity and shared fixed-block anchors at a mid-block appointment start.

The same proposal has three counts. Each addition or removal affects one person in one session.
- The jobs history API returns the number of operations as change_count (apps/api/serialization.py).
  Three additions plus three removals give 6 operations. Recent runs uses zero for "Nothing to apply"
  and does not display the count.
- The Review breakdown and its ordinary footer Apply button count edits (_proposal_changes in
  packages/domain/rota_summary.py and changeCount in apps/web/src/app.ts). Removing and adding back the
  same person in the same session to change details counts as one edit. A swap to another person counts
  as two edits. Here the single detail change reduces 6 operations to 5 edits.
- "Replaced N" counts all 3 removals, including the pure removal (packages/domain/generation.py replacement_summary).

The details dialog counts operations for "Apply all 6 changes" and "Apply chosen". With all rows selected,
"Preview chosen" reports 6 of 6 operations retained, or 5 of 6 if the pure removal is held. The Review footer
also counts retained operations (6 or 5) when the job carries a ready or partial reconciliation receipt.
The read-only preview does not attach that receipt to the job.

Likewise, 274 removals + 269 additions = 543 operations would yield 427 edits only with 116 same-person,
same-session pairs. The two totals alone cannot establish that overlap.

Apply re-checks the proposal (packages/domain/proposal_reconciliation.py reconcile): a bundle that adds a new
mandatory finding is held back and named. Selection preview runs the same reconciliation before Apply.
"""
from collections import Counter
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
import uuid
from zoneinfo import ZoneInfo

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import json_value
from packages.contracts.schemas import ParticipantInput
from packages.domain.generation import replacement_summary
from packages.domain.proposal_reconciliation import overlay
from packages.domain.rota_summary import generation_fix_lists
from packages.domain.time import aware
from packages.domain.validation import evaluate
from .test_generation_apply_scale import completed_proposal


def utc(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc)
    if isinstance(value, dict):
        return {k: utc(v) for k, v in value.items()}
    if isinstance(value, list):
        return [utc(v) for v in value]
    return value


def normal(participant):
    """Every ParticipantInput field (times, segments, participation, fixed, overtime, lead, supervisor), not provenance."""
    fields = {k: participant[k] for k in ParticipantInput.model_fields if k in participant}
    return json.dumps(json_value(utc(ParticipantInput.model_validate(fields).model_dump())), sort_keys=True)


def rows_by_shift(shifts):
    return {s['id']: Counter(normal(p) for p in s['participants']) for s in shifts}


@pytest.mark.parametrize('drop_needs_cover', [False, True], ids=['all-changes-fit', 'gap-making-removal-held'])
def test_change_units_preview_and_apply_keep_every_retained_assignment(h, drop_needs_cover):
    a, b, c = h.seed['people'][:3]
    day = lambda n, hour: f'2026-10-0{4 + n}T{hour}:00:00+02:00'
    optional = h.configure('assignment_types', {'name': 'Optional synthetic proposal duty', 'starts_on': '2020-01-01',
                           'definition': {'requirements': []}})['record']['id']
    workspace = h.workspace()
    for n, people in enumerate(([a], [a], [], [b], [c])):
        typ = None if drop_needs_cover and n == 3 else optional  # None: the seed type, which needs one person
        workspace = h.shift(workspace, start=day(n, '08'), end=day(n, '12'), people=people, typ=typ)['workspace']
    before = h.snapshot(workspace)
    shifts = sorted(before['shifts'], key=lambda s: s['start'])
    swap, detail, empty, drop, keep = shifts

    def row(shift, pid, **extra):  # complete rows, as the solver writes them
        return json_value(ParticipantInput.model_validate(
            {'person_id': pid, 'start': shift['start'], 'end': shift['end'], **extra}).model_dump())

    def removal(shift):
        p, = shift['participants']
        return {'shift_id': shift['id'], 'assignment_id': p['id'], 'person_id': p['person_id']}

    s, e = aware(detail['start']), aware(detail['end'])
    split = [{'start': s.isoformat(), 'end': (s + timedelta(hours=1)).isoformat()},
             {'start': (e - timedelta(hours=1)).isoformat(), 'end': e.isoformat()}]
    additions = [{'shift_id': swap['id'], 'participant': row(swap, b)},           # swap a -> b: 2 edits
                 {'shift_id': detail['id'], 'participant': row(detail, a, team_lead=True, fixed=True, segments=split)},
                 {'shift_id': empty['id'], 'participant': row(empty, c)}]          # pure addition: 1 edit
    removals = [removal(swap), removal(detail), removal(drop)]                     # drop: pure removal, 1 edit
    job = completed_proposal(h, workspace, additions, removals)
    result = {'status': 'candidate_with_gaps', 'additions': additions, 'removals': removals}

    # The jobs history API counts each addition and removal as one operation.
    history = h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs']
    assert next(j for j in history if j['id'] == job['id'])['result']['change_count'] == 6
    # The worker's breakdown from the frozen input should match the ordinary Review footer's edit count.
    with transaction(h.app.state.engine) as db:
        frozen = deepcopy(db.get(m.Job, job['id']).input_snapshot)
    projection = generation_fix_lists(frozen, result)
    assert 'fix_list_fallback' not in projection and '_fix_list_presentation_error' not in projection, projection
    assert sum(r['changes'] for r in projection['changes_by_cause']) == 5
    same_person_same_session = ({(x['shift_id'], x['participant']['person_id']) for x in additions}
                                & {(x['shift_id'], x['person_id']) for x in removals})
    assert same_person_same_session == {(detail['id'], a)}
    assert 5 == len(additions) + len(removals) - len(same_person_same_session)
    # "Replaced N" counts every removal, including the pure removal with no addition in its session.
    assert replacement_summary({'people': {}}, removals)['replaced_count'] == 3

    # Selection preview returns retained operation indexes at the same revision used for Apply.
    payload = {'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Apply the synthetic previewed proposal'}
    response = h.client('coordinator').post(
        '/api/planner/selection-preview?revision=' + str(workspace['revision']), json=payload)
    assert response.status_code == 200, response.text
    preview = response.json()
    kept = [0, 1] if drop_needs_cover else [0, 1, 2]
    assert (preview['status'], preview['validation_current']) == ('partial' if drop_needs_cover else 'ready', True)
    assert (preview['addition_indexes'], preview['removal_indexes']) == ([0, 1, 2], kept)
    retained = {**result, 'removals': [removals[i] for i in kept]}
    # Compute edits locally. The 6 or 5 retained operations correspond to 5 or 4 edits respectively.
    assert len(additions) + len(kept) - len(same_person_same_session) == (4 if drop_needs_cover else 5)
    assert h.snapshot(workspace)['shifts'] == before['shifts']  # preview wrote nothing

    applied = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
    receipt = applied['reconciliation']
    assert receipt['status'] == 'applied'
    assert (sorted(receipt['addition_indexes']), sorted(receipt['removal_indexes'])) == (
        preview['addition_indexes'], preview['removal_indexes'])
    held = [(p['code'], p['shift_id'], p['person_ids'], p['addition_indexes'], p['removal_indexes'])
            for p in receipt['conflicting_placements']]
    if drop_needs_cover:
        assert held == [('MANDATORY_CONFLICT', drop['id'], [b], [], [2])], held
        reasons = receipt['conflicting_placements'][0]['findings']
        assert any(f['code'] == 'COVERAGE_GAP' and f['shift_id'] == drop['id'] for f in reasons), reasons
    else:
        assert held == []
    assert next(j for j in h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs']
                if j['id'] == job['id'])['status'] == 'applied'

    # Complete assignment rows with multiplicity: the pre-Apply selection, built here without overlay.
    after = h.snapshot(applied['workspace'])['shifts']
    gone = {r['assignment_id'] for r in retained['removals']}
    expected = {sh['id']: [p for p in sh['participants'] if p['id'] not in gone] for sh in before['shifts']}
    for x in additions:
        expected[x['shift_id']].append(x['participant'])
    assert rows_by_shift(after) == rows_by_shift([{'id': k, 'participants': v} for k, v in expected.items()])
    people = {sh['id']: sorted((p['person_id'], p['team_lead'], len(p['segments'])) for p in sh['participants'])
              for sh in after}
    assert people == {swap['id']: [(b, False, 0)], detail['id']: [(a, True, 2)], empty['id']: [(c, False, 0)],
                      drop['id']: [(b, False, 0)] if drop_needs_cover else [], keep['id']: [(c, False, 0)]}
    # Provenance: added rows get new server IDs from this run; untouched and held rows keep theirs.
    old = {p['id']: p for sh in before['shifts'] for p in sh['participants']}
    survivors = {p['id'] for sh in after for p in sh['participants'] if p['id'] in old}
    assert survivors == {keep['participants'][0]['id']} | ({drop['participants'][0]['id']} if drop_needs_cover else set())
    for sh in after:
        for p in sh['participants']:
            if p['id'] in old:
                assert (p['source'], p['source_run_id']) == (old[p['id']]['source'], old[p['id']]['source_run_id'])
            else:
                assert (p['source'], p['source_run_id']) == ('auto_schedule', job['id'])


# Shared 28-day fixed block. The anchor is a department-wide date; the person's appointment starts 3 days later.
ANCHOR, APPOINTED = date(2026, 9, 28), date(2026, 10, 1)
RESET = ANCHOR + timedelta(days=28)  # 2026-10-26: the next block runs to 2026-11-23, across the month end
FIRST, SECOND = '2026-09-28', '2026-10-26'


def cap_rule(**changes):
    return {'kind': 'block_quota', 'starts_on': '2026-09-01', 'repeat': True, 'metric': 'duties',
            'comparison': 'maximum', 'amount': 4, 'window_alignment': 'fixed', 'window_days': 28,
            'window_anchor_on': ANCHOR.isoformat(), **changes}


def appointments(data, person, *spans):
    own = [m for m in data['memberships'] if m['person_id'] == person]
    assert own, 'the seed gives the person a department membership'
    data['memberships'] = [m for m in data['memberships'] if m['person_id'] != person] + [
        {**own[0], 'id': f'{own[0]["id"]}-{i}', 'starts_on': first.isoformat(),
         'ends_on': last.isoformat() if last else None} for i, (first, last) in enumerate(spans)]
    return data


def rota(h, person, days, first, last, *, people=True, typ=None):
    workspace = h.workspace(start=first.isoformat(), end=last.isoformat())
    for d in days:
        workspace = h.shift(workspace, start=f'{d}T08:00:00+02:00', end=f'{d}T12:00:00+02:00',
                            people=[person] if people else [], typ=typ)['workspace']
    return workspace


def ledger(report, policy_id, person):
    """(effective start, end, amount, actual, status) of each block row, in date order."""
    return sorted((r['starts_on'], r['ends_on'], float(r['amount']), float(r['actual']), r['status'])
                  for r in report['quota_report']['rows'] if r['policy_id'] == policy_id and r['person_id'] == person)


def cap_breaches(report, policy_id, person, zone):
    """(local block start, actual, amount) of each cap finding."""
    return sorted((aware(f['start']).astimezone(ZoneInfo(zone)).date().isoformat(),
                   float(f['detail']['actual']), float(f['detail']['amount']))
                  for f in report['findings'] if f['code'] == 'QUOTA_ABOVE_MAXIMUM'
                  and f.get('person_id') == person and f.get('rule_id') == policy_id)


def blocks(*rows):
    """Expected ledger rows from (start, end, actual): cap 4 throughout, no proration configured."""
    return [(a, b, 4.0, float(n), 'above_maximum' if n > 4 else 'met') for a, b, n in rows]


def assert_ledger(data, policy_id, person, expected):
    full, quota = evaluate(data), evaluate(data, quota_only=True)
    for report in (full, quota):
        assert report['quota_report']['complete'], report['quota_report']
        assert ledger(report, policy_id, person) == expected, ledger(report, policy_id, person)
    zone = data['organisation']['timezone']
    assert cap_breaches(full, policy_id, person, zone) == [(a, n, 4.0) for a, _, _, n, s in expected
                                                          if s == 'above_maximum']
    return full


def days(first, count):
    return [first + timedelta(days=i) for i in range(count)]


DATE_CASES = [  # (id, dates, appointment spans, actual in the first block, actual in the second)
    ('four-then-reset', days(RESET - timedelta(days=4), 5), [(APPOINTED, None)], 4, 1),
    ('five-first-block', days(RESET - timedelta(days=5), 5), [(APPOINTED, None)], 5, 0),
    ('five-across-month-end', [RESET + timedelta(days=i) for i in (2, 3, 4, 6, 7)], [(APPOINTED, None)], 0, 5),
    ('five-adjacent-appointments', days(date(2026, 10, 13), 5),
     [(APPOINTED, date(2026, 10, 15)), (date(2026, 10, 15), None)], 5, 0),
]


@pytest.mark.parametrize('effective', ['2026-09-01', '2026-10-01'], ids=['rule-before-anchor', 'rule-from-oct-1'])
@pytest.mark.parametrize('dates,spans,first,second', [c[1:] for c in DATE_CASES], ids=[c[0] for c in DATE_CASES])
def test_validator_and_report_ledger_count_the_shared_anchor_block(h, dates, spans, first, second, effective):
    person = h.seed['people'][0]
    policy = h.policy(cap_rule(starts_on=effective), {'person_id': person})
    data = appointments(h.snapshot(rota(h, person, dates, APPOINTED, date(2026, 11, 9))), person, *spans)
    # The block phase stays on the shared anchor (never re-anchored to 1 Oct, which would end it on 29 Oct); a rule
    # effective from 1 Oct only clips the first block's start. No proration is configured, so the cap stays 4.
    assert_ledger(data, policy['id'], person,
                  blocks((max(FIRST, effective), SECOND, first), (SECOND, '2026-11-23', second)))


def test_history_before_the_rota_counts_in_the_same_shared_block(h):
    """Duties published in an earlier rota sit in the same block as the next rota's first days."""
    person = h.seed['people'][0]
    policy = h.policy(cap_rule(), {'person_id': person})
    earlier = rota(h, person, days(date(2026, 10, 19), 4), APPOINTED, date(2026, 10, 25))
    h.publish(earlier)
    # The published four plus 25 Oct make 5 in the first block; 26 Oct starts the next block at 1.
    for extra, expected in ((RESET - timedelta(days=1), blocks((FIRST, SECOND, 5), (SECOND, '2026-11-23', 0))),
                            (RESET, blocks((SECOND, '2026-11-23', 1)))):
        later = rota(h, person, [extra], extra, extra + timedelta(days=7))
        assert_ledger(appointments(h.snapshot(later), person, (APPOINTED, None)), policy['id'], person, expected)


def forced(data, person, *duty_days):
    """Mandatory one-duty minimum on exactly these days for the person, and nothing on any other day."""
    return [primitive(data, {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
                             'starts_on': d.isoformat(), 'ends_on': (d + timedelta(days=1)).isoformat()},
                      scope={'person_id': person}) for d in duty_days]


def with_cap(data, policy_id, amount):
    value = deepcopy(data)
    caps = [p for p in value['policies'] if p['id'] == policy_id]
    assert len(caps) == 1, 'the snapshot carries the cap rule once'
    caps[0]['definition']['rule']['amount'] = amount
    return value


def solve(data):
    from packages.domain import cp_sat
    return cp_sat.generate(deepcopy(data), 20, deterministic=True)


def assert_placed_exactly(data, result, person, duty_days):
    assert result['status'] == 'candidate_feasible', (result['status'], result.get('issues'))
    assert result['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, result['solver_status']
    by_day = {s['start'][:10]: s['id'] for s in data['shifts']}
    assert Counter((a['shift_id'], a['participant']['person_id']) for a in result['additions']) == Counter(
        (by_day[d.isoformat()], person) for d in duty_days)


def assert_infeasible(result):
    assert (result['status'], result['solver_status'], result['additions']) == ('requirements_conflict', 'INFEASIBLE', []), (
        result['status'], result.get('solver_status'), result.get('message'), result.get('issues'))


SOLVER_LEDGERS = {  # rows meeting each case's own rota, for a feasible placement of all five duties
    'four-then-reset': ((FIRST, SECOND, 4), (SECOND, '2026-11-23', 1)),
    'five-first-block': ((FIRST, SECOND, 5),),
    'five-across-month-end': ((SECOND, '2026-11-23', 5),),
    'five-adjacent-appointments': ((FIRST, SECOND, 5),),
}


@pytest.mark.parametrize('case', DATE_CASES, ids=[c[0] for c in DATE_CASES])
def test_solver_honours_the_shared_anchor_block(h, case):
    label, dates, spans, first, second = case
    person = h.seed['people'][0]
    policy = h.policy(cap_rule(), {'person_id': person})
    typ = h.configure('assignment_types', {'name': 'Optional synthetic counted duty', 'starts_on': '2020-01-01',
                      'definition': {'requirements': []}})['record']['id']
    workspace = rota(h, person, dates, dates[0], dates[-1] + timedelta(days=1), people=False, typ=typ)
    data = appointments(h.snapshot(workspace), person, *spans)
    data['policies'] = [*data['policies'], *forced(data, person, *dates)]
    # Control: the same forced run with only the cap raised to 5 places all five duties exactly.
    roomy = with_cap(data, policy['id'], 5)
    result = solve(roomy)
    assert_placed_exactly(roomy, result, person, dates)
    expected = [(a, b, 5.0, float(n), 'met') for a, b, n in SOLVER_LEDGERS[label]]
    placed = overlay(roomy, result, range(len(result['additions'])), [], transient=True)
    assert ledger(evaluate(placed), policy['id'], person) == expected
    # The cap of 4 alone decides: five in one shared block is infeasible, four plus one across the reset is not.
    result = solve(data)
    if max(first, second) > 4:
        assert_infeasible(result)
    else:
        assert_placed_exactly(data, result, person, dates)
        placed = overlay(data, result, range(len(result['additions'])), [], transient=True)
        assert_ledger(placed, policy['id'], person, blocks(*SOLVER_LEDGERS[label]))


def test_solver_counts_published_history_in_the_shared_block(h):
    person = h.seed['people'][0]
    policy = h.policy(cap_rule(), {'person_id': person})
    typ = h.configure('assignment_types', {'name': 'Optional synthetic counted duty', 'starts_on': '2020-01-01',
                      'definition': {'requirements': []}})['record']['id']
    h.publish(rota(h, person, days(date(2026, 10, 19), 4), APPOINTED, date(2026, 10, 25)))
    for extra, feasible in ((RESET - timedelta(days=1), False), (RESET, True)):
        later = rota(h, person, [extra], extra, extra + timedelta(days=7), people=False, typ=typ)
        data = appointments(h.snapshot(later), person, (APPOINTED, None))
        data['policies'] = [*data['policies'], *forced(data, person, extra)]
        if feasible:
            assert_placed_exactly(data, solve(data), person, [extra])
        else:
            assert_infeasible(solve(data))
            roomy = with_cap(data, policy['id'], 5)
            assert_placed_exactly(roomy, solve(roomy), person, [extra])


# Synthetic audit checks. Each builds one seeded session and evaluates the shared validator (and, where the audit
# names it, CP-SAT); rules are injected as primitive policies exactly as catalogue lines expand them (scope_of).
SELECTED = '00000000-0000-4000-8000-000000000391'


def primitive(data, rule, line=None, ident=None, severity='mandatory', scope=None):
    from packages.contracts.schemas import PolicyDefinition
    from packages.domain.rule_lines import scope_of
    department = data['types'][data['shifts'][0]['assignment_type_id']]['department_id']
    return {'id': ident or str(uuid.uuid4()), 'revision': 1, 'name': 'Synthetic audit rule', 'active': True,
            'status': 'active', 'department_id': department, 'starts_on': '2020-01-01', 'ends_on': None,
            'kind': rule['kind'], 'definition': PolicyDefinition.model_validate(
                {'rule': rule, 'scope': scope if scope is not None else scope_of(line or {}),
                 'severity': severity}).model_dump(mode='json')}


def who(field, *values):
    return {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': list(values)}]}


def session(h, people, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00', workspace=None):
    return h.shift(workspace or h.workspace(), start=start, end=end, people=people)['workspace']


def rank(data, *people):
    department = data['types'][data['shifts'][0]['assignment_type_id']]['department_id']
    data['categories'][SELECTED] = {'active': True}
    data['memberships'] += [{'person_id': p, 'department_id': department, 'category_id': SELECTED,
                             'starts_on': '2020-01-01', 'ends_on': None} for p in people]


def codes(data, code, policy_id=None):
    return [f for f in evaluate(data)['findings'] if f['code'] == code and (policy_id is None or f.get('rule_id') == policy_id)]


@pytest.mark.parametrize('total,ranked,rank_breach,total_breach', [
    (2, 2, True, False),   # rank subset over its ceiling (1) while the total is within its cap (2)
    (3, 1, False, True),   # total over its cap while the rank subset is within its ceiling
    (3, 3, True, True),
    (2, 1, False, False),
])
def test_audit_a_rank_subset_ceiling_is_independent_of_the_total_cap(h, total, ranked, rank_breach, total_breach):
    people = h.seed['people'][:total]
    assert len(people) == total, 'the seed has enough synthetic people'
    data = h.snapshot(session(h, people))
    rank(data, *people[:ranked])
    whole = primitive(data, {'kind': 'maximum_participants', 'maximum': 2})
    subset = primitive(data, {'kind': 'maximum_participants', 'maximum': 1}, {'who': who('category_ids', SELECTED)})
    data['policies'] = [whole, subset]
    assert bool(codes(data, 'SCOPED_PARTICIPANT_LIMIT', subset['id'])) is rank_breach
    assert bool(codes(data, 'SCOPED_PARTICIPANT_LIMIT', whole['id'])) is total_breach


@pytest.mark.parametrize('cap,breach', [(2, True), (3, False)])
def test_audit_b_uncapped_per_supervisor_setting_never_lifts_session_capacity(h, cap, breach):
    supervisor, first, second = h.seed['people'][1], h.seed['people'][0], h.seed['people'][2]
    for trainee in (first, second):
        h.command('coordinator', 'membership.create', {'person_id': trainee,
            'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Uncapped synthetic training', 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': None,
            'require_pairing': True}}})['record']
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    people = [{'person_id': pid, 'start': start, 'end': end, 'participation': 'trainee',
               'supervisor_person_id': supervisor, 'fixed': True} for pid in (first, second)]
    people.append({'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor', 'fixed': True})
    data = h.snapshot(h.shift(h.workspace(), typ=typ['id'], people=people)['workspace'])
    limit = primitive(data, {'kind': 'maximum_participants', 'maximum': cap})
    data['policies'] = [*data['policies'], limit]
    assert not codes(data, 'SUPERVISOR_CAPACITY')  # explicit "no per-supervisor cap" stays uncapped
    assert bool(codes(data, 'SCOPED_PARTICIPANT_LIMIT', limit['id'])) is breach


def sunday_line(person, weekdays=(6,)):
    return {'id': str(uuid.uuid4()), 'who': who('person_ids', person), 'weekdays': list(weekdays),
            'numbers': {'apply': {'value': None, 'level': 'mandatory'}}}


@pytest.mark.parametrize('weekdays,error', [
    ([], ('weekdays', 'too_short')), ([2, 2], ((), 'value_error')), ([7], ((), 'value_error')),
    ([-1], ((), 'value_error'))], ids=['empty', 'duplicate', 'seven', 'negative'])
def test_audit_c_fixed_weekday_line_rejects_values_it_cannot_apply(weekdays, error):
    from pydantic import ValidationError
    from packages.contracts.schemas import RuleLine
    person = str(uuid.uuid4())
    RuleLine.model_validate(sunday_line(person))  # the same line with a valid weekday is accepted
    with pytest.raises(ValidationError) as caught:
        RuleLine.model_validate(sunday_line(person, weekdays))
    problem, = caught.value.errors()
    loc, kind = error
    assert (problem['loc'], problem['type']) == ((loc,) if loc else (), kind), problem
    if kind == 'value_error':
        assert 'Use unique weekdays Monday=0 through Sunday=6' in problem['msg'], problem


def test_audit_c_sunday_keep_off_line_blocks_sunday_and_leaves_monday_eligible(h):
    person = h.seed['people'][0]
    sunday, monday = date(2026, 10, 4), date(2026, 10, 5)  # 2026-10-04 is a Sunday (weekday 6)
    proposed = h.command('coordinator', 'rule.propose', {'catalogue_id': 'keep_off', 'lines': [sunday_line(person)],
                         'reason': 'Synthetic Sunday keep-off line'})['record']
    live = h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review'},
                     proposed['id'], proposed['revision'])['record']
    # Active one-duty minimums on exactly Sunday and Monday, loaded with their quota context like any rule.
    sunday_min, monday_min = (h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
                                        'starts_on': d.isoformat(), 'ends_on': (d + timedelta(days=1)).isoformat()},
                                       {'person_id': person}) for d in (sunday, monday))
    typ = h.configure('assignment_types', {'name': 'Optional synthetic weekday duty', 'starts_on': '2020-01-01',
                      'definition': {'requirements': []}})['record']['id']
    # Validation: the person placed on both days breaks the line on Sunday only.
    workspace = h.workspace(start=sunday.isoformat(), end=(monday + timedelta(days=1)).isoformat())
    workspace = h.shift(workspace, start=f'{sunday}T08:00:00+02:00', end=f'{sunday}T12:00:00+02:00', people=[person],
                        typ=typ, seed_restricted=True)['workspace']
    workspace = h.shift(workspace, start=f'{monday}T08:00:00+02:00', end=f'{monday}T12:00:00+02:00', people=[person],
                        typ=typ)['workspace']
    placed = h.snapshot(workspace)
    by_day = {s['start'][:10]: s['id'] for s in placed['shifts']}
    blocked = [f for f in evaluate(placed)['findings'] if f['code'] == 'RESTRICTION' and f.get('person_id') == person]
    assert {f['shift_id'] for f in blocked} == {by_day[sunday.isoformat()]}, blocked
    # Solving: a forced duty on each day is infeasible only because of Sunday; Monday alone is placed.
    empty = h.snapshot(rota(h, person, [sunday, monday], sunday, monday + timedelta(days=1), people=False, typ=typ))
    both, only_monday = deepcopy(empty), deepcopy(empty)
    assert {sunday_min['id'], monday_min['id']} <= {p['id'] for p in both['policies']}
    only_monday['policies'] = [p for p in both['policies'] if p['id'] != sunday_min['id']]
    assert_infeasible(solve(both))
    assert_placed_exactly(only_monday, solve(only_monday), person, [monday])
    # Control: without the keep-off line the same forced pair is placed, so the line (not the days) decided.
    unrestricted = deepcopy(both)
    unrestricted['policies'] = [p for p in both['policies'] if live['id'] not in (p['id'], p.get('_source_policy_id'))]
    assert len(unrestricted['policies']) < len(both['policies'])
    assert_placed_exactly(unrestricted, solve(unrestricted), person, [sunday, monday])


@pytest.mark.parametrize('grant,counted', [('affirmative', True), ('unknown', False), ('revoked', False)])
def test_audit_d_only_an_affirmative_capability_counts(h, grant, counted):
    person = h.seed['people'][0]
    data = h.snapshot(session(h, [person]))
    department = data['types'][data['shifts'][0]['assignment_type_id']]['department_id']
    data['capabilities'][SELECTED] = {'active': True}
    if grant != 'unknown':
        data['grants'].append({'person_id': person, 'department_id': department, 'capability_id': SELECTED,
                               'service_id': None, 'revoked': grant == 'revoked', 'starts_on': '2020-01-01', 'ends_on': None})
    cover = primitive(data, {'kind': 'minimum_cover', 'minimum': 1}, {'who': who('capability_ids', SELECTED)})
    data['policies'] = [*data['policies'], cover]
    assert bool(codes(data, 'SCOPED_COVERAGE_GAP', cover['id'])) is not counted


@pytest.mark.parametrize('on_rotation,evening,blocked', [
    (True, True, True), (True, False, False), (False, True, False), (False, False, False)])
def test_audit_e_rotation_evening_filter_needs_both_the_rotation_and_the_evening(h, on_rotation, evening, blocked):
    person = h.seed['people'][0]
    start, end = (('2026-10-04T19:00:00+02:00', '2026-10-04T23:00:00+02:00') if evening
                  else ('2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'))
    data = h.snapshot(session(h, [person], start, end))
    data.setdefault('rotation_types', {})[SELECTED] = {'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
    data.setdefault('cohorts', {})[SELECTED] = {'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
    if on_rotation:
        data.setdefault('rotations', []).append({'person_id': person, 'rotation_type_id': SELECTED,
                                                 'cohort_id': SELECTED, 'starts_on': '2020-01-01', 'ends_on': '2027-01-01'})
    keep_off = primitive(data, {'kind': 'restriction'},
                         {'who': who('rotation_type_ids', SELECTED), 'start_time': '18:00', 'end_time': '24:00'})
    data['policies'] = [*data['policies'], keep_off]
    assert bool(codes(data, 'RESTRICTION', keep_off['id'])) is blocked
