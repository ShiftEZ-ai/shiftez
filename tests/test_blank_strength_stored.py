"""What an earlier build stored about a rota that lost a must through a blank strength: it is out of date, and says the breach when asked again."""
import sys
from contextlib import contextmanager

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.worker import main as worker
from packages.domain import cp_sat, generation, rule_lines, solver_rules, validation
from tests.test_generation_superseded_apply import _superseded_apply_sqlite_pool, apply, cp_sat_engine, h  # noqa: F401
from tests.test_rule_catalogue_api import line, person
from tests.test_rule_catalogue_in_force import add_policy
from tests.unit_seed import fast_shift, fast_workspace

RULE = 'Synthetic duties per week'


@contextmanager
def numbered(patch, validator, compiler, greedy):
    """This build under other engine numbers, in every module that keeps one of its own."""
    with patch.context() as other:
        for module in [module for name, module in sys.modules.items() if name.startswith(('apps.', 'packages.'))]:
            for number, value in (('ENGINE_VERSION', validator), ('COMPILER_VERSION', compiler), ('ALGORITHM_VERSION', greedy)):
                if hasattr(module, number):
                    other.setattr(module, number, value)
        yield other


@contextmanager
def earlier_build(patch):
    """v0.1.3: its engine numbers, and its reading, in which nobody of the rank had a must left."""
    resolved = rule_lines._expanded

    def lost(*args):
        return tuple(copy for copy in resolved(*args) if copy.get('name') != RULE or copy['definition']['severity'] != 'mandatory')
    with numbered(patch, 'manual-core-75', 'cp-sat-75', 'bounded-greedy-54') as past:
        past.setattr(rule_lines, '_expanded', lost)
        yield


def limits(h):  # noqa: F811
    """Everyone at most three duties a week, the rank at most two with the strength left blank, one person one as advice."""
    rank = {'conditions': [{'field': 'category_ids', 'values': [h.seed['category']]}]}
    week = {'max_duties': {'window': 'week'}}
    lines = [line(who=who, settings=week, numbers={'max': {'value': value, 'level': level}}) for who, value, level in (
        (None, 3, 'mandatory'), (rank, 2, None), (person(h.seed['people'][0]), 1, 'medium'))]
    return add_policy(h, {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'lines': lines}, name=RULE,
                      approved_by=h.seed['identities']['approver'])


def rota(h, people, days=('05', '06', '07')):  # noqa: F811
    draft = fast_workspace(h, 'Synthetic stored rota')
    for day in days:
        draft = fast_shift(h, draft, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00', people=people)['workspace']
    return draft


def stored(h, draft):  # noqa: F811
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft['id'])
        return row.status, row.validation


def breaches(findings, rule):
    return {f['code'] for f in findings if f['rule_id'] == rule['id'] and f['severity'] == 'error'}


STEPS = [((), 'submit', 'coordinator'), (('submit',), 'approve', 'approver'), (('submit', 'approve'), 'publish', 'coordinator')]


@pytest.mark.parametrize('before,action,role', STEPS, ids=[step[1] for step in STEPS])
def test_a_rota_that_passed_the_earlier_check_is_refused_at_its_next_step(h, monkeypatch, before, action, role):  # noqa: F811
    rule = limits(h)
    with earlier_build(monkeypatch):
        draft = rota(h, [h.seed['people'][0]])
        assert h.lifecycle(draft, 'validate')['validation']['valid']
        draft = h.detail(draft)['workspace']
        for step in before:
            draft = h.lifecycle(draft, step, 'approver' if step == 'approve' else 'coordinator')['workspace']
        assert h.detail(draft)['workspace']['validation_current'] is True
    status, old = stored(h, draft)
    assert old['valid'] and old['engine_version'] == 'manual-core-75'
    shown = h.detail(draft)
    assert shown['workspace']['validation_current'] is False and shown['review_progress']['stale_inputs'] is bool(before)
    if action == 'approve':  # refused before any check: the submission rests on the earlier one
        refused = h.lifecycle(draft, action, role, status=409)['error']
        assert refused['code'] == 'STALE_INPUTS' and 'Reopen this rota, check it and submit it again' in refused['message']
    else:
        refused = h.lifecycle(draft, action, role, status=422)['error']
        assert refused['code'] == 'VALIDATION_FAILED'
        assert breaches(refused['details']['findings'], rule) == {'MAX_DUTIES'}
    assert stored(h, draft)[0] == status  # nothing moved on, and nothing was written over


@pytest.mark.parametrize('before,action,role', STEPS[1:], ids=[step[1] for step in STEPS[1:]])
def test_a_rota_without_a_breach_goes_through_its_steps_again(h, monkeypatch, before, action, role):  # noqa: F811
    limits(h)
    with earlier_build(monkeypatch):
        draft = rota(h, [h.seed['people'][0]], days=('05', '06'))
        for step in before:
            draft = h.lifecycle(draft, step, 'approver' if step == 'approve' else 'coordinator')['workspace']
    refused = h.lifecycle(draft, action, role, status=409)['error']
    assert refused['code'] == 'STALE_INPUTS'
    assert ('Reopen this rota, check it, submit it again and obtain renewed approval before publishing' if action == 'publish'
            else 'Reopen this rota, check it and submit it again') in refused['message']
    draft = h.lifecycle(h.detail(draft)['workspace'], 'reopen')['workspace']
    for step, who in (('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator')):
        draft = h.lifecycle(draft, step, who)['workspace']
    assert draft['status'] == 'published'


def test_an_open_draft_shows_its_earlier_check_as_out_of_date_and_the_breach_when_checked_again(h, monkeypatch):  # noqa: F811
    rule = limits(h)
    with earlier_build(monkeypatch):
        draft = rota(h, [h.seed['people'][0]])
        h.lifecycle(draft, 'validate')
        draft = h.detail(draft)['workspace']
        assert draft['validation_current'] is True
    assert h.detail(draft)['workspace']['validation_current'] is False
    fresh = h.lifecycle(draft, 'validate')['validation']
    assert not fresh['valid'] and breaches(fresh['findings'], rule) == {'MAX_DUTIES'}
    draft = h.detail(draft)['workspace']
    assert draft['validation_current'] is True
    with earlier_build(monkeypatch):  # one step back: the newer check is out of date there too, and nothing fails
        assert h.detail(draft)['workspace']['validation_current'] is False
        assert h.lifecycle(draft, 'validate')['validation']['valid']
        draft = h.detail(draft)['workspace']
    assert h.detail(draft)['workspace']['validation_current'] is False  # and forward again
    assert not h.lifecycle(draft, 'validate')['validation']['valid']


def test_a_published_rota_stays_and_its_check_says_the_breach(h, monkeypatch):  # noqa: F811
    rule = limits(h)
    with earlier_build(monkeypatch):
        draft = rota(h, [h.seed['people'][0]])
        for step, role in (('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator')):
            draft = h.lifecycle(draft, step, role)['workspace']
    [publication] = h.get('coordinator', '/api/publications')['publications']
    issued = h.get('coordinator', f"/api/publications/{publication['id']}")
    assert issued['original_validation']['valid'] and len(issued['snapshot']['shifts']) == 3  # what was issued stays
    shown = h.detail(draft)['workspace']
    assert shown['status'] == 'published' and shown['validation_current'] is False
    # The page's summary checks it again: one cause that must be fixed, new since it was issued.
    fix_list = h.get('coordinator', f"/api/workspaces/{draft['id']}/summary")['fix_list']
    assert fix_list['summary']['must'] == 1 and fix_list['summary']['since']['new'] == 1
    [cause] = [row for row in fix_list['causes'] if row['level'] == 'must']
    assert cause['person_ids'] == [h.seed['people'][0]] and rule['name'] in cause['meta']
    assert stored(h, draft)[1]['valid']  # the stored evidence is not rewritten


def finished_run(h, draft):  # noqa: F811
    job = h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'generation'},
                    revision=h.detail(draft)['workspace']['revision'])['job']
    assert worker.process_one(h.app.state.engine, settings=h.settings)
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert job['status'] == 'succeeded' and job['result']['additions'], (job['status'], job.get('error_code'))
    assert job['result_stale'] is False
    return job


def refused_at_apply(h, draft, job):  # noqa: F811
    before = [shift['participants'] for shift in h.detail(draft)['shifts']]
    assert h.get('coordinator', '/api/jobs/' + job['id'])['job']['result_stale'] is True
    refused = apply(h, draft, job, status=409)['error']
    assert (refused['code'], refused['message']) == ('STALE_SCHEDULER', 'The scheduler changed; generate a fresh proposal before applying')
    assert [shift['participants'] for shift in h.detail(draft)['shifts']] == before


def test_a_finished_result_of_the_earlier_build_is_never_applied(h, monkeypatch):  # noqa: F811
    limits(h)
    with earlier_build(monkeypatch):
        draft = rota(h, [])
        job = finished_run(h, draft)
    refused_at_apply(h, draft, job)


def test_a_finished_result_of_the_full_solver_is_never_applied_under_another_number(cp_sat_engine, monkeypatch):  # noqa: F811
    h = cp_sat_engine  # noqa: F811
    draft = rota(h, [])
    job = finished_run(h, draft)
    with numbered(monkeypatch, validation.ENGINE_VERSION, 'cp-sat-next', generation.ALGORITHM_VERSION):
        refused_at_apply(h, draft, job)


def begun_run(h, monkeypatch, *, prepared):  # noqa: F811
    """A run asked for under the earlier build. `prepared`: its worker has also taken it and frozen its inputs, then stops for the update."""
    with earlier_build(monkeypatch):
        draft = rota(h, [])
        job = h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'generation'},
                        revision=h.detail(draft)['workspace']['revision'])['job']
        if prepared:
            claim = worker.retry_write(h.app.state.engine, worker.claim_job)
            worker.prepare_deferred_generation(h.app.state.engine, claim, h.settings)
            assert claim['input']['compiler_version'] == 'cp-sat-75'
    if prepared:  # its lease runs out
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Job, job['id']).heartbeat_at = m.now().replace(year=2020)
    worker.process_one(h.app.state.engine, settings=h.settings)
    return draft, h.get('coordinator', '/api/jobs/' + job['id'])['job']


def test_a_run_that_waited_during_the_update_is_solved_by_this_build(cp_sat_engine, monkeypatch):  # noqa: F811
    h = cp_sat_engine  # noqa: F811
    limits(h)
    draft, job = begun_run(h, monkeypatch, prepared=False)
    assert job['status'] == 'succeeded' and job['result_stale'] is False
    assert job['result']['algorithm_version'] == solver_rules.COMPILER_VERSION and job['result']['validation']['valid']
    placed = [row['participant']['person_id'] for row in job['result']['additions']]
    assert len(placed) == 3 and placed.count(h.seed['people'][0]) <= 2


def test_a_run_going_during_the_update_ends_without_a_result(cp_sat_engine, monkeypatch):  # noqa: F811
    h = cp_sat_engine  # noqa: F811
    limits(h)
    draft, job = begun_run(h, monkeypatch, prepared=True)
    assert (job['status'], job['error_code'], job.get('result')) == ('failed', 'STALE_SCHEDULER', None)
    assert job['result_stale'] is True  # the page asks for a new run
    assert not any(shift['participants'] for shift in h.detail(draft)['shifts'])


def test_one_case_reads_the_same_in_every_place(h):  # noqa: F811
    """The rota check, both schedulers, the score, why a person cannot take a duty, who a rule applies to, and the rule's own check."""
    rule, who = limits(h), h.seed['people'][0]
    lines = rule['definition']['rule']['lines']
    draft = rota(h, [who])
    # The rota check: line 2 is the breach, line 3 stays advice.
    check = h.lifecycle(draft, 'validate')['validation']
    assert {(f['severity'], f['detail']['line']) for f in check['findings'] if f['rule_id'] == rule['id']} == {('error', 1), ('warning', 2)}
    # Which rule applies to this person: the must of line 2 and the advice of line 3, never the replaced line 1.
    applies = h.get('coordinator', f'/api/policies/applies?person_id={who}&day=2026-10-05')['rules']
    assert {(row['severity'], row['own_line']['line']) for row in applies if row['policy_id'] == rule['id']} == {('mandatory', 1), ('advisory', 2)}
    # The rule's check: line 1 gives way to line 2; line 3 replaces nothing and says that both apply.
    said = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={'catalogue_version': 2, 'lines': lines}).json()
    assert [(row['line'], row['winners']) for row in said['overlaps']] == [(0, [1])]
    relation = said['relations'][lines[2]['id']]
    assert (relation['overrides'], relation['reason'], relation['both_apply'], relation['effective_numbers']) == (False, 'strength_differs', True, {'max': 1})
    # Both schedulers, from the snapshot the worker reads, and the score of what they return.
    from packages.domain.score import schedule_score
    empty = h.snapshot(rota(h, []))
    empty['planning_population'] = {row['id']: [who] for row in empty['shifts']}
    for definition in (*(row['definition'] for row in empty['types'].values()), *(row['type_snapshot']['definition'] for row in empty['shifts'])):
        definition['requirements'] = [{**row, 'minimum': 0, 'target': 1} for row in definition['requirements']]  # wanted, not required
    for engine in (cp_sat.generate, generation.generate):
        result = engine(empty, 5, deterministic=True)
        assert len(result['additions']) == 2, (result['status'], len(result['additions']))
        assert result['validation']['valid']
    scored = h.snapshot(h.detail(draft)['workspace'])
    score = schedule_score(scored, validation.evaluate(scored), scored['department'].get('generation_defaults'))
    assert score['blocking_count'] and not score['publishable']
    # Why this person cannot take a third duty of the week.
    open_day = fast_workspace(h, 'Synthetic open day')
    for day, people in (('05', [who]), ('06', [who]), ('07', [])):
        open_day = fast_shift(h, open_day, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00', people=people)['workspace']
    [third] = [row for row in h.detail(open_day)['shifts'] if not row['participants']]
    reply = h.client('coordinator').post('/api/planner/why', json={'workspace_id': open_day['id'], 'expected_revision': open_day['revision'],
                                                                   'shift_ids': [third['id']], 'person_id': who})
    assert reply.status_code == 200, reply.text
    assert 'MAX_DUTIES' in reply.text
