"""A mandatory rule added after a draft was made binds that draft: its page, Submit, Approve, Publish and Auto-schedule."""
from functools import partial

import pytest

from apps.worker.main import process_one
from packages.domain.cp_sat import generate
from .test_rotation_leave_policy import resident
from .test_template_scheduler_audit import use_cp_sat

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
FRIDAY, SATURDAY = (tuple(f'2026-10-{day}T{hour}:00+02:00' for hour in ('08:00', '12:00')) for day in ('09', '10'))
RULES = {'person': 'MIN_REST', 'duty': 'CONSECUTIVE_DUTY_DAYS', 'days': 'MAX_DUTIES', 'cohort': 'MIN_REST', 'rotation': 'MIN_REST'}


def prepare(h, about):
    """The person's programme records, where the rule is about them; made before the draft."""
    if about not in ('cohort', 'rotation'):
        return {}
    kind, rotation, _ = resident(h)
    return {'cohort_id': rotation['cohort_id'], 'rotation_type_id': kind['id']}


def add_rule(h, about, records):
    """Two duties on following days, 20 hours apart, break each of these."""
    rest = {'kind': 'min_rest', 'hours': 30}
    rule, scope = {
        'person': (rest, {'person_id': h.seed['people'][0]}),
        'duty': ({'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [h.seed['type']], 'maximum': 1}, {}),
        'days': ({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'weekdays': [4, 5]}),
        'cohort': (rest, {'conditions': {'match': 'all', 'conditions': [
            {'field': 'cohort_ids', 'op': 'any', 'values': [records.get('cohort_id')]}]}}),
        'rotation': (rest, {'rotation_type_id': records.get('rotation_type_id')}),
    }[about]
    return h.policy(rule, scope)


def step(h, rota, action, role='coordinator', status=(200, 409, 422)):
    revision = h.detail(rota)['workspace']['revision']
    return h.command(role, f'workspace.{action}', {'reason': 'Synthetic decision'}, rota['id'], revision, status=status)


def must_fix(h, rota):
    causes = h.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")['causes']
    return {key.split('|')[0] for cause in causes if cause['level'] == 'must' for key in cause['finding_keys']}


def refused_for(reply, code):
    error = reply['error']
    return error['code'] == 'VALIDATION_FAILED' and code in {row['code'] for row in error['details']['findings']}


@BOTH
@pytest.mark.parametrize('about', RULES)
def test_a_rule_added_after_the_draft_stops_a_rota_that_breaks_it(h, about):
    code, records = RULES[about], prepare(h, about)
    drafts = []
    for name in ('Added before the approval', 'Added after the approval'):
        rota = h.workspace(name) if not drafts else h.workspace(name, '2026-10-04', '2026-10-12')
        for day in (FRIDAY, SATURDAY):
            rota = h.shift(rota, *day)['workspace']
        drafts.append(rota)
    before, after = drafts
    step(h, after, 'submit', status=200)
    step(h, after, 'approve', 'approver', status=200)
    add_rule(h, about, records)
    # The draft: its page says so at once, and Submit refuses.
    assert code in must_fix(h, before)
    assert refused_for(step(h, before, 'submit'), code)
    # The approved rota: Publish refuses; reopened, it is a draft like the other.
    assert refused_for(step(h, after, 'publish'), code)
    step(h, after, 'reopen', status=200)
    assert code in must_fix(h, after) and refused_for(step(h, after, 'submit'), code)


@BOTH
def test_a_rule_added_between_submit_and_approve_asks_for_a_new_check(h):
    rota = h.workspace()
    for day in (FRIDAY, SATURDAY):
        rota = h.shift(rota, *day)['workspace']
    step(h, rota, 'submit', status=200)
    add_rule(h, 'person', {})
    assert step(h, rota, 'approve', 'approver')['error']['code'] == 'STALE_INPUTS'


@BOTH
def test_a_change_of_a_published_rota_keeps_a_rule_added_since(h):
    rota = h.shift(h.workspace(), *FRIDAY)['workspace']
    publication = h.publish(rota)['publication_id']
    change = h.workspace('Synthetic change', base=publication)
    add_rule(h, 'person', {})
    refused = h.shift(change, *SATURDAY, status=(200, 422))
    if 'error' not in refused:
        assert 'MIN_REST' in must_fix(h, change)
        assert refused_for(step(h, change, 'submit'), 'MIN_REST')
    else:
        assert 'MIN_REST' in str(refused['error'])


@BOTH
@pytest.mark.parametrize('about', [None, *RULES])
def test_auto_schedule_keeps_a_rule_added_after_the_draft(h, about):
    """One person is free for the second day. Without a rule they are placed; with it the place stays open."""
    use_cp_sat(h)
    records = prepare(h, about)
    person, *others = h.seed['people']
    for other in others:
        h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'recorded_leave',
            'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-11T00:00:00+02:00', 'private_reason': 'Synthetic leave'})
    rota = h.shift(h.workspace(), *FRIDAY, people=[person])['workspace']
    rota = h.shift(rota, *SATURDAY, people=[])['workspace']
    if about:
        add_rule(h, about, records)
    rota = h.detail(rota)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation',
        'generation_options': {'mode': 'fill_gaps'}}, revision=rota['revision'])['job']
    assert process_one(h.app.state.engine, settings=h.settings, scheduler=partial(generate, time_budget_seconds=5))
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert job['status'] == 'succeeded', job.get('error_code')
    placed = {row['participant']['person_id'] for row in job['result'].get('additions') or []}
    assert placed == (set() if about else {person})
