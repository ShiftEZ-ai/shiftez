"""Overtime may depend on a mandatory maximum that is stored as a quota. Beside a minimum, or in an older weekly quota, that maximum
counts as a limit now (issue 4633), and overtime depends on it as before. A plain limit was never such a maximum."""
import copy
import json
from random import Random

import pytest

from packages.contracts import rule_catalogue
from packages.domain import rule_lines
from packages.domain.conditions import active_rules, resolved_rule_context
from packages.domain.generation import allocation_overtime_allowed, overtime_authority, overtime_cap_ids
from packages.domain.rule_groups import is_cap, overtime_cap
from packages.domain.solver_resume import SEMANTIC_PREPARATION_KEYS
from tests.rota_strategies import DEPARTMENT, uid

from .test_clinical_overtime_authority import END, START, standing_offer
from .test_maximum_beside_a_minimum import drawn_rule
from .test_maximum_stored import before, forget_readings
from .test_overtime_extra_cover import extra_type
from .test_rule_catalogue_api import approve, line, person, propose

DATES = {'starts_on': '2026-10-04', 'ends_on': '2026-12-01'}


def maximum(h, typ, *, older, overtime='include', days=None, measure='scheduled_hours'):
    """At most 40 hours, or 5 duties, in a calendar week or in any `days` days, for one person."""
    me, most = h.seed['people'][0], 40 if measure == 'scheduled_hours' else 5
    window = {'window_alignment': 'rolling', 'window_days': days} if days else {'window_alignment': 'calendar_week'}
    if older:
        return h.policy({'kind': 'block_quota', 'metric': measure, 'comparison': 'maximum', 'amount': most, 'overtime': overtime, **DATES, **window},
                        {'assignment_type_id': typ, 'person_id': me})
    period = {'kind': 'rolling', 'days': days, **DATES} if days else {'kind': 'calendar_week', **DATES}
    row = line(who=person(me), measure=measure, period=period, settings={'block_quota': {'overtime': overtime}},
               numbers={'min': {'value': 0, 'level': 'mandatory'}, 'max': {'value': most, 'level': 'mandatory'}})
    return approve(h, propose(h, 'workload_limit', [row], catalogue_version=2)['record'])


def allowed(h, rota):
    snapshot = h.snapshot(h.detail(rota)['workspace'])
    return allocation_overtime_allowed(resolved_rule_context(snapshot), snapshot['shifts'][0], h.seed['people'][0])


@pytest.mark.parametrize('older', [False, True], ids=['a catalogue line', 'an older quota'])
@pytest.mark.parametrize('more,said', [({}, True), ({'overtime': 'exclude'}, False), ({'overtime': 'only'}, True), ({'days': 7}, True), ({'measure': 'duties'}, True)],
                         ids=['a week', 'without overtime', 'overtime only', 'any 7 days', 'duties'])
def test_overtime_depends_on_the_maximum_as_before(h, monkeypatch, older, more, said):
    """An offer and an open rota from the build before, then the same offer saved today. A maximum that leaves overtime out never allowed any."""
    typ = extra_type(h, extra_cover=False)['id']
    with before(monkeypatch):
        cap = maximum(h, typ, older=older, **more)
        offer = standing_offer(h, h.seed['people'][0], typ, cap)
        rota = h.shift(h.workspace(), start=START, end=END, people=[], typ=typ)['workspace']
        assert allowed(h, rota) is said
    assert allowed(h, rota) is said
    h.command('approver', 'policy.retire', {'reason': 'Offer it anew'}, offer['id'], offer['revision'])
    assert allowed(h, rota) is False or said  # an open rota keeps what it captured until it is refreshed
    standing_offer(h, h.seed['people'][0], typ, cap)
    assert allowed(h, h.shift(h.workspace('Another week'), start=START, end=END, people=[], typ=typ)['workspace']) is said


def test_a_rota_that_switches_the_maximum_off_pauses_the_overtime_that_depends_on_it(h):
    typ = extra_type(h, extra_cover=False)['id']
    cap = maximum(h, typ, older=True)
    standing_offer(h, h.seed['people'][0], typ, cap)
    rota = h.shift(h.workspace(), start=START, end=END, people=[], typ=typ)['workspace']
    assert allowed(h, rota) is True
    rota = h.command('coordinator', 'workspace.rule_adjust', {'policy_id': cap['id'], 'mode': 'off', 'reason': 'Off for this rota'}, rota['id'],
                     h.detail(rota)['workspace']['revision'])['workspace']
    assert allowed(h, rota) is False


def older(rnd, name, **more):
    """An older quota with any of its settings: only some of its maximums count as a limit."""
    low, high = sorted(rnd.sample(range(1, 7), 2))
    comparison = rnd.choice(['maximum', 'maximum', 'range', 'minimum'])
    window = rnd.choice([{'window_alignment': 'calendar_week'}, {'window_alignment': 'rolling', 'window_days': rnd.choice([1, 2, 7, 28, 40])},
                         {'window_alignment': 'calendar_month'}, {'window_alignment': 'fixed', 'window_days': 7}, {}])
    rule = {'kind': 'block_quota', 'metric': rnd.choice(['scheduled_hours', 'duties', 'session_units']), 'comparison': comparison, 'amount': low,
            **({'maximum_amount': high} if comparison == 'range' else {}), 'starts_on': '2026-10-01', 'ends_on': '2026-12-01',
            'overtime': rnd.choice(['include', 'exclude', 'only']), 'assignment_type_ids': [], 'participation': [], **window}
    return {'id': uid(name), 'name': name, 'kind': 'block_quota', 'department_id': DEPARTMENT, 'status': rnd.choice(['active', 'active', 'retired']), 'active': True,
            'approved_by': uid('approver'), 'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': {'scope': {}, 'severity': rnd.choice(['mandatory', 'mandatory', 'advisory']), 'strength': 'medium', 'rule': rule, **more}}


def authority(rows):
    """What overtime may depend on: every limit with its sources, as the page, the check and both schedulers get it."""
    limits, _ = overtime_authority({'policies': rows}, {'policies': rows}, DEPARTMENT, ())
    said = [[row['sources'], row['pins'], {key: row['cap'].get(key) for key in ('id', 'kind', 'starts_on', 'ends_on', 'template_line', '_quota_full_window')},
             row['cap']['definition']['severity'], row['cap']['definition']['rule'], row['cap']['definition']['scope']] for row in limits]
    return json.loads(json.dumps(sorted(said, key=str), default=str)), sorted(overtime_cap_ids({'policies': rows}))


def test_overtime_reads_the_same_maximums_as_the_build_before(monkeypatch):
    """Catalogue rules and older quotas at random, some retired and replaced, advisory, or without overtime."""
    seen = 0
    for seed in range(200):
        rnd = Random(f'authority:{seed}')
        rows = [older(rnd, f'older-{n}') for n in range(rnd.randint(1, 3))]
        rows.append(older(rnd, 'successor', replaces_id=rows[0]['id'], merged_ids=[rows[0]['id']]))
        rows.append({**drawn_rule(rnd, False)[0], 'status': rnd.choice(['active', 'active', 'retired']), 'approved_by': uid('approver')})
        with monkeypatch.context() as past:
            for reader in (rule_lines, rule_catalogue):
                past.setattr(reader, 'maximum_as_limit', lambda quota, value: None)
            forget_readings()
            then = authority(copy.deepcopy(rows))
        forget_readings()
        assert authority(copy.deepcopy(rows)) == then, seed
        seen += any('_stored_quota' in row for row in active_rules(copy.deepcopy(rows)))
    assert seen > 50


def test_a_plain_or_advisory_limit_never_grants_overtime():
    """Only a mandatory maximum stored as a quota does. The mark survives a scheduler run that is taken up again."""
    rule = {'kind': 'block_quota', 'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 40, 'starts_on': '2026-10-01', 'ends_on': '2026-12-01',
            'window_alignment': 'calendar_week', 'overtime': 'include', 'assignment_type_ids': [], 'participation': []}
    row = {**older(Random(1), 'one'), 'status': 'active'}
    quota = {**row, 'definition': {**row['definition'], 'severity': 'mandatory', 'rule': rule}}
    plain = {**quota, 'kind': 'max_hours', 'definition': {**quota['definition'], 'rule': {'kind': 'max_hours', 'hours': 40, 'window': 'week', 'include_overtime': True}}}

    def grants(policy):
        return [is_cap(overtime_cap(row)) for row in active_rules([copy.deepcopy(policy)])]
    assert grants(quota) == [True]
    assert grants(plain) == [False]
    assert grants({**quota, 'definition': {**quota['definition'], 'severity': 'advisory'}}) == [False]
    assert not any(grants({**quota, 'active': False})) and not any(grants({**quota, 'status': 'retired'}))
    assert '_stored_quota' in SEMANTIC_PREPARATION_KEYS
