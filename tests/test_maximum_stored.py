"""What was stored about an open rota before a maximum counted the same beside a minimum (issue 4633) is out of date.

Four hours here and four recorded outside the rota in one week, at most six. Nothing in the stored inputs changed since:
only the engine numbers say that the answer is another one now."""
from contextlib import contextmanager
from functools import partial

import pytest

from apps.worker import main as worker
from packages.contracts import rule_catalogue
from packages.domain import rule_lines
from packages.domain.cp_sat import generate
from .test_blank_strength_stored import breaches, numbered, stored
from .test_generation_superseded_apply import apply
from .test_rule_catalogue_api import approve, line, propose
from .test_template_scheduler_audit import use_cp_sat

WEEK = {'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'window_alignment': 'calendar_week'}


def forget_readings():
    """A process keeps the rules it has read. The two builds are two processes, so neither knows the other's."""
    for kept in vars(rule_lines).values():
        if hasattr(kept, 'cache_clear') and kept.__module__ == rule_lines.__name__:
            kept.cache_clear()


@contextmanager
def before(patch):
    """The build before: its engine numbers, and its reading, in which a maximum beside a minimum stays a quota."""
    with numbered(patch, 'manual-core-77', 'cp-sat-77', 'bounded-greedy-55') as past:
        for reader in (rule_lines, rule_catalogue):  # a line's maximum, and that of an older quota
            past.setattr(reader, 'maximum_as_limit', lambda quota, value: None)
        forget_readings()
        yield
    forget_readings()


def busy_rota(h, *, open_place=False):
    person = h.seed['people'][0]
    rule = approve(h, propose(h, 'hours_per_period', [line(
        numbers={'min': {'value': 0, 'level': 'mandatory'}, 'max': {'value': 6, 'level': 'mandatory'}}, settings={'block_quota': WEEK},
        who={'conditions': [{'field': 'person_ids', 'values': [person]}]})])['record'])
    h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'external_commitment', 'private_reason': 'Synthetic work',
                                                     'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T12:00:00+02:00'})
    rota = h.workspace('Synthetic week', '2026-10-04', '2026-10-18')
    start, end = '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'
    rota = h.shift(rota, start, end, people=[{'person_id': person, 'start': start, 'end': end}])['workspace']
    if open_place:
        rota = h.shift(rota, '2026-10-14T08:00:00+02:00', '2026-10-14T12:00:00+02:00', people=[])['workspace']
    return h.detail(rota)['workspace'], rule


def test_a_stored_check_is_out_of_date_and_says_the_breach_when_asked_again(h, monkeypatch):
    with before(monkeypatch):
        rota, rule = busy_rota(h)
        assert not breaches(h.lifecycle(rota, 'validate')['validation']['findings'], rule)
        rota = h.detail(rota)['workspace']
        assert rota['validation_current'] is True
    assert stored(h, rota)[1]['engine_version'] == 'manual-core-77'
    assert h.detail(rota)['workspace']['validation_current'] is False
    assert breaches(h.lifecycle(rota, 'validate')['validation']['findings'], rule) == {'MAX_HOURS'}


@pytest.mark.parametrize('engine', ['cp_sat', 'legacy'])
def test_a_finished_auto_schedule_result_is_never_applied(h, monkeypatch, engine):
    if engine == 'cp_sat':
        use_cp_sat(h)
    with before(monkeypatch):
        rota, _ = busy_rota(h, open_place=True)
        job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation',
                        'generation_options': {'mode': 'fill_gaps'}}, revision=rota['revision'])['job']
        options = {'scheduler': partial(generate, time_budget_seconds=5)} if engine == 'cp_sat' else {}
        assert worker.process_one(h.app.state.engine, settings=h.settings, **options)
        job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
        assert job['status'] == 'succeeded' and job['result']['additions'] and job['result_stale'] is False, job.get('error_code')
    assert h.get('coordinator', '/api/jobs/' + job['id'])['job']['result_stale'] is True
    assert apply(h, h.detail(rota)['workspace'], job, status=409)['error']['code'] == 'STALE_SCHEDULER'


@pytest.mark.parametrize('updated', [False, True])
def test_a_trial_of_a_rule_has_to_be_run_once_more(h, monkeypatch, updated):
    use_cp_sat(h)

    def activate(proposal, job):
        reply = h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review', 'check_job_ids': [job['id']]},
                          proposal['id'], proposal['revision'], status=(200, 409, 422))
        return (reply.get('error') or {}).get('code')

    with before(monkeypatch):
        rota, _ = busy_rota(h)
        proposal = h.command('coordinator', 'policy.create', {
            'name': 'Synthetic proposal', 'owner': 'Test policy owner', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
            'definition': {'rule': {'kind': 'max_duties', 'maximum': 6, 'window': 'week'}, 'severity': 'mandatory'}})['record']
        job = h.command('approver', 'job.create', {'workspace_id': rota['id'], 'kind': 'feasibility', 'rule_changes': [
            {'policy_id': proposal['id'], 'expected_revision': proposal['revision']}]}, revision=rota['revision'])['job']
        assert worker.process_one(h.app.state.engine, settings=h.settings)
        if not updated:
            assert activate(proposal, job) is None
    if updated:
        assert activate(proposal, job) == 'RULE_CHECK_REQUIRED'


def test_a_published_rota_stays_as_it_is(h, monkeypatch):
    with before(monkeypatch):
        rota, rule = busy_rota(h)
        h.publish(rota)
        [publication] = h.get('coordinator', '/api/publications')['publications']
        issued = h.get('coordinator', f"/api/publications/{publication['id']}")
    kept = stored(h, rota)
    after = h.get('coordinator', f"/api/publications/{publication['id']}")
    assert h.detail(rota)['workspace']['status'] == 'published' and stored(h, rota) == kept
    assert after['snapshot'] == issued['snapshot'] and after['original_validation'] == issued['original_validation']
    assert not breaches(after['original_validation']['findings'], rule)
