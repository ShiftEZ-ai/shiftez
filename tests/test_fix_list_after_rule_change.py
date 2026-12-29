"""An open draft after a rule was changed: its Fix list says "must fix" only for what stops Submit."""
from functools import partial

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.snapshots import domain_snapshot
from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS
from packages.domain import cp_sat, generation
from packages.domain.validation import evaluate
from .test_mandatory_rule_after_draft import FRIDAY, SATURDAY
from .test_rule_catalogue_api import approve, line, person, propose
from .test_todays_lists import step, worked

THURSDAY = ('2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00')
FEWER, MORE = [FRIDAY], [THURSDAY, FRIDAY, SATURDAY]


def limit(h, side, value, level, before=None):
    """The number of duties a week that one person has, as version 1 of the rule or, with `before`, as the next one."""
    lines = [line(who=person(h.seed['people'][0]), numbers={side: {'value': value, 'level': level}},
                  measure='duties', period={'kind': 'calendar_week'})]
    if before:
        lines[0]['id'] = before['definition']['rule']['lines'][0]['id']
    known = {'policy_id': before['id'], 'revision': before['revision']} if before else {}
    return approve(h, propose(h, 'workload_limit', lines, catalogue_version=2, **known)['record'])


def read(h, rota, rule):
    """What the draft says of this rule, and what Submit answers."""
    check = h.lifecycle(h.detail(rota)['workspace'], 'validate')['validation']
    page = h.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")
    causes = [cause['level'] for cause in page['causes'] if any(row.get('rule_id') == rule['id'] for row in cause['evidence'])]
    return {'findings': sorted(row['severity'] for row in check['findings'] if row['rule_id'] == rule['id']), 'causes': sorted(causes),
            'must': page['summary']['must'], 'submit_blocked': page['summary']['submit_blocked'], 'submit': step(h, rota, 'submit')}


CHANGES = {
    'a relaxed minimum': (FEWER, ('min', 2, 'mandatory'), ('min', 1, 'mandatory'), 0),
    'a raised maximum': (MORE, ('max', 2, 'mandatory'), ('max', 3, 'mandatory'), 0),
    'a limit that became advice': (MORE, ('max', 2, 'mandatory'), ('max', 2, 'high'), 0),
    'advice that became a limit': (MORE, ('max', 2, 'high'), ('max', 2, 'mandatory'), 1),
    'a raised maximum that is still broken': (MORE, ('max', 1, 'mandatory'), ('max', 2, 'mandatory'), 1),
    'a tightened maximum': (MORE, ('max', 3, 'mandatory'), ('max', 2, 'mandatory'), 1)}


@pytest.mark.parametrize('change', CHANGES)
def test_the_fix_list_says_must_only_for_what_stops_submit(h, change):
    days, before, after, must = CHANGES[change]
    rule = limit(h, *before)
    rota = worked(h, days)
    rule = limit(h, *after, before=rule)
    said = read(h, rota, rule)
    print(change, said)
    assert (said['submit'] == 'accepted') == (must == 0), said
    assert said['must'] == must and said['submit_blocked'] == bool(must), said
    assert said['causes'].count('must') == must and len(said['causes']) <= 1, said


def both_answers(h, rota):
    """Every must of the open draft and of what Submit reads, by what is wrong, for whom and when."""
    said = []
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, rota['id'])
        for submit in (False, True):
            check = evaluate(domain_snapshot(db, workspace, current_mandatory=submit))
            said.append({(row['code'], row['person_id'], row['shift_id'], row['start'], row['end'])
                         for row in check['findings'] if row['severity'] == 'error'})
    return said


def two_people(h, first, second, before=None):
    """One rule with a number of duties a week for each of two people; None leaves a person out."""
    kept = {row['who']['conditions'][0]['values'][0]: row['id'] for row in before['definition']['rule']['lines']} if before else {}
    lines = []
    for ident, number in zip(h.seed['people'], (first, second)):
        if number is not None:
            row = line(who=person(ident), numbers={'max': dict(zip(('value', 'level'), number))}, measure='duties', period={'kind': 'calendar_week'})
            lines.append({**row, 'id': kept.get(ident, row['id'])})
    known = {'policy_id': before['id'], 'revision': before['revision']} if before else {}
    return approve(h, propose(h, 'workload_limit', lines, catalogue_version=2, **known)['record'])


MUST, ADVICE = 'mandatory', 'high'
LATER = {  # What the two people's limits become after the draft, one step after another, and who still breaks today's.
    'relaxed, then stricter again': ([((3, MUST), (3, MUST)), ((2, MUST), (3, MUST))], {0}),
    'relaxed for one person only': ([((3, MUST), (2, MUST))], {1}),
    'advice for one person only': ([((2, ADVICE), (2, MUST))], {1}),
    'one person left out': ([((2, MUST), None)], {0}),
    'advice, then a limit again': ([((2, ADVICE), (2, ADVICE)), ((2, MUST), (3, MUST))], {0}),
    'raised from none at all': ([((3, MUST), (3, MUST))], set())}


@pytest.mark.parametrize('change', LATER)
def test_the_draft_and_submit_name_the_same_people(h, change):
    steps, broken = LATER[change]
    start = 0 if change == 'raised from none at all' else 2
    rota = worked(h, MORE, people=h.seed['people'][:2])
    rule = two_people(h, (start, MUST), (start, MUST))
    rota = h.refresh_draft_baseline(h.detail(rota)['workspace'])
    for numbers in steps:
        rule = two_people(h, *numbers, before=rule)
    draft, submit = both_answers(h, rota)
    assert draft == submit and {row[1] for row in submit} == {h.seed['people'][n] for n in broken}, (draft, submit)


def test_a_rule_that_was_switched_off_stops_nothing(h):
    rule = limit(h, 'max', 2, MUST)
    rota = worked(h, MORE)
    h.command('approver', 'policy.retire', {'reason': 'Synthetic withdrawal'}, rule['id'], rule['revision'])
    assert both_answers(h, rota) == [set(), set()]
    said = read(h, rota, rule)
    assert said['must'] == 0 and said['submit'] == 'accepted', said


def test_an_edit_may_break_only_the_older_limit_and_the_change_is_said_once(h):
    rule = two_people(h, (2, MUST), (2, MUST))
    rota = worked(h, [FRIDAY, SATURDAY], people=h.seed['people'][:2])
    two_people(h, (3, MUST), (3, MUST), before=rule)
    rota = h.shift(rota, *THURSDAY, people=h.seed['people'][:2])['workspace']
    assert both_answers(h, rota) == [set(), set()]
    page = h.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")
    [cause] = [row for row in page['causes'] if row['action']['kind'] == 'review_changes']
    assert cause['level'] == 'could' and set(cause['person_ids']) == set(h.seed['people'][:2])
    assert cause['sentence'].startswith('The department has changed this rule')
    # Read again on the department's rules of today, there is nothing left to say.
    rota = h.refresh_draft_baseline(h.detail(rota)['workspace'])
    page = h.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")
    assert not [row for row in page['causes'] if row['action']['kind'] == 'review_changes']


def test_auto_schedule_keeps_the_older_limit_until_the_draft_is_refreshed(h):
    """Both people have two duties already. The department now allows three, yet this draft still fills on two."""
    for other in h.seed['people'][2:]:
        h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'recorded_leave',
            'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-11T00:00:00+02:00', 'private_reason': 'Synthetic leave'})
    rule = two_people(h, (2, MUST), (2, MUST))
    rota = worked(h, [FRIDAY, SATURDAY], people=h.seed['people'][:2])
    rota = h.shift(rota, *THURSDAY, people=[])['workspace']
    two_people(h, (3, MUST), (3, MUST), before=rule)
    for solve in (partial(cp_sat.generate, time_budget_seconds=5), generation.generate):
        assert not solve(h.snapshot(rota)).get('additions')
    rota = h.refresh_draft_baseline(h.detail(rota)['workspace'])
    for solve in (partial(cp_sat.generate, time_budget_seconds=5), generation.generate):
        assert solve(h.snapshot(rota))['additions']


def safety_rules(h):
    """A rule of every safety kind that the two duties on following days break: one person, supervising the other. Each has
    the number the draft was made with and the more generous one of later; without a number the rule is withdrawn."""
    typ, clinic = h.seed['type'], h.seed['services'][0]
    slots = {'service_id': clinic, 'from_type_id': typ, 'from_start': '08:00', 'from_days_before': 1, 'to_type_id': typ, 'to_start': '08:00'}
    return {'restriction': {'weekdays': [4]}, 'forbidden_transition': {'from_type_ids': [typ], 'to_type_ids': [typ]},
            'min_rest': ('duty_spacing', 'min', 30, 8, {}),
            'max_consecutive_duty_days': ('consecutive_duty_days', 'max', 1, 3, {'assignment_type_ids': [typ]}),
            'rest_after_duty_run': ('rest_after_duty_run', 'min', 48, 8, {'assignment_type_ids': [typ], 'run_days': 1}),
            'minimum_cover': ('people_per_session', 'min', 3, 1, {}), 'maximum_participants': ('people_per_session', 'max', 1, 3, {}),
            'team_lead_requirement': ('team_leads', 'min', 2, 1, {}), 'supervision_limit': ('supervision', 'max', 0, 2, {'mode': 'capacity'}),
            'handover_overlap': ('handover_overlap', 'min', 60, 30, slots)}


@pytest.mark.parametrize('kind', sorted(ALWAYS_MANDATORY_KINDS))
def test_a_safety_rule_of_the_draft_binds_on_after_the_department_relaxed_it(h, kind):
    """The draft and Submit both keep the stricter version, which the draft was made with, as a must."""
    supervisor, trainee = h.seed['people'][:2]
    rota = h.workspace()
    for start, end in (FRIDAY, SATURDAY):
        hours = {'start': start, 'end': end}
        rota = h.shift(rota, start, end, people=[{'person_id': supervisor, **hours},
                                                 {'person_id': trainee, 'supervisor_person_id': supervisor, **hours}])['workspace']
    wanted = safety_rules(h)[kind]
    if isinstance(wanted, dict):
        rule = h.policy({'kind': kind, **wanted})
    else:
        entry, side, strict, generous, settings = wanted
        row = line(numbers={side: {'value': strict, 'level': MUST}}, **({'settings': {kind: settings}} if settings else {}))
        rule = approve(h, propose(h, entry, [row], catalogue_version=2)['record'])
    rota = h.refresh_draft_baseline(h.detail(rota)['workspace'])
    before, submit = both_answers(h, rota)
    assert before and before == submit, (before, submit)
    if isinstance(wanted, dict):
        h.command('approver', 'policy.retire', {'reason': 'Synthetic withdrawal'}, rule['id'], rule['revision'])
    else:
        row = {**rule['definition']['rule']['lines'][0], 'numbers': {side: {'value': generous, 'level': MUST}}}
        approve(h, propose(h, entry, [row], catalogue_version=2, policy_id=rule['id'], revision=rule['revision'])['record'])
    draft, submit = both_answers(h, rota)
    assert draft == submit and before <= draft, (before, draft, submit)


def test_older_mandatory_limit_is_not_scored_as_an_advisory_goal(h):
    """An older mandatory cap stays mandatory in active_rules so score_review_lines never scores it as a low goal."""
    from packages.domain.score import schedule_score, score_review_lines

    rule = limit(h, 'max', 2, MUST)
    rota = worked(h, MORE)
    limit(h, 'max', 3, MUST, before=rule)
    data = h.snapshot(rota)
    check = evaluate(data)
    assert not any(f['severity'] == 'error' for f in check['findings'])
    assert any(f['severity'] == 'warning' and f['rule_id'] == rule['id'] and f['detail'].get('older_version')
               for f in check['findings'])
    review = score_review_lines(data, check)
    assert not [row for row in review['lines'] if row['rule_id'] == rule['id']]
    scored = schedule_score(data, check)
    assert not [row for row in scored['contributions'] if row.get('rule_id') == rule['id']]
