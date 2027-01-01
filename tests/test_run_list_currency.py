"""A finished run that nobody applied yet: the list of runs says whether it is still current, and Apply never trusts it."""
import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import job_reads
from tests.test_duty_alternation_history import alternation, next_rota
from tests.test_generation_sequence import work

DATABASES = ['h', pytest.param('pg', marks=pytest.mark.postgres)]
CHANGES = ['the rota', 'the earlier draft', 'a new baseline']
ZONE = '+02:00'


def add_session(h, draft, start, end, people):
    return h.shift(h.detail(draft)['workspace'], start=start + ZONE, end=end + ZONE, people=people)


def finished_run(h):
    """A rota planned from an earlier draft, with one run that proposes one person for its open session."""
    h.policy({'kind': 'min_rest', 'hours': 12})
    first = add_session(h, h.workspace('Earlier draft', '2026-10-04', '2026-10-11'),
                        '2026-10-05T08:00:00', '2026-10-05T12:00:00', [])['workspace']
    second = h.command('coordinator', 'workspace.create', {'name': 'Rota planned from it', 'starts_on': '2026-10-11',
        'ends_on': '2026-10-18', 'context_draft_id': first['id']})['workspace']
    second = add_session(h, second, '2026-10-11T08:00:00', '2026-10-11T12:00:00', [])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': second['id'], 'kind': 'generation'},
                    revision=second['revision'])['job']
    work(h)
    [addition] = h.get('coordinator', '/api/jobs/' + job['id'])['job']['result']['additions']
    return first, second, job['id'], addition['participant']['person_id']


def change_scoring(h):
    """The department's score weights: a draft keeps its captured ones until its baseline is refreshed."""
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        department.generation_defaults = {**(department.generation_defaults or {}), 'scoring': {
            'weights': {'coverage': 36, 'rules': 25, 'fairness': 25, 'preferences': 10, 'stability': 5}}}
        department.revision += 1


def make(h, change, first, second, person):
    """The proposed person can no longer take the session after the first two; the third changes only what is captured."""
    if change == 'the rota':
        add_session(h, second, '2026-10-11T09:00:00', '2026-10-11T13:00:00', [person])
    elif change == 'the earlier draft':
        add_session(h, first, '2026-10-10T19:00:00', '2026-10-10T23:00:00', [person])
    else:
        h.refresh_draft_baseline(h.detail(second)['workspace'])


class Runs:
    """The two lists of runs as a planner's open pages keep them."""

    def __init__(self, h, draft, job_id):
        self.client, self.job_id, self.shown = h.client('coordinator'), job_id, {}
        self.paths = {'rota': '/api/jobs?workspace_id=' + draft['id'], 'department': '/api/jobs'}

    def read(self, name):
        old = self.shown.get(name)
        response = self.client.get(self.paths[name], headers={'If-None-Match': old.headers['etag']} if old else {})
        assert response.status_code in (200, 304), response.text
        if response.status_code == 200:
            self.shown[name] = response
        [job] = [job for job in self.shown[name].json()['jobs'] if job['id'] == self.job_id]
        assert self.shown[name].json() == self.client.get(self.paths[name]).json()
        return response.status_code, job['currency']


@pytest.mark.parametrize('listed', ['rota', 'department'])
@pytest.mark.parametrize('change', CHANGES)
@pytest.mark.parametrize('backend', DATABASES)
def test_the_list_of_runs_follows_what_a_run_was_planned_from(cp_sat_engine, backend, change, listed):
    h = cp_sat_engine
    first, second, job_id, person = finished_run(h)
    if change == 'a new baseline':
        change_scoring(h)
    runs = Runs(h, second, job_id)
    assert [runs.read(listed), runs.read(listed)] == [(200, 'current'), (304, 'current')]

    make(h, change, first, second, person)

    assert runs.read(listed) == (200, 'revalidation_required')


@pytest.mark.parametrize('backend', DATABASES)
def test_the_list_of_runs_is_not_sent_again_for_an_unrelated_draft(cp_sat_engine, backend):
    h = cp_sat_engine
    _, second, job_id, person = finished_run(h)
    other = h.workspace('Unrelated draft', '2026-11-01', '2026-11-08')
    runs = Runs(h, second, job_id)
    assert [runs.read(name) for name in runs.paths] == [(200, 'current')] * 2

    add_session(h, other, '2026-11-03T08:00:00', '2026-11-03T12:00:00', [person])

    assert [runs.read(name) for name in runs.paths] == [(304, 'current')] * 2


@pytest.mark.parametrize('backend', DATABASES)
def test_an_old_publication_that_an_alternation_counts_reaches_the_runs_and_balance(cp_sat_engine, backend):
    """The turns of a duty alternation go back further than the weeks around a rota (test_duty_alternation_history.py)."""
    h = cp_sat_engine
    people = h.seed['people'][:2]
    alternation(h, people, sequence_starts_on='2026-10-05')
    old = add_session(h, h.workspace(), '2026-10-06T08:00:00', '2026-10-06T12:00:00', people[:1])['workspace']
    draft = next_rota(h)
    job = h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'generation'}, revision=draft['revision'])['job']
    work(h)
    h.command('coordinator', 'workspace.validate', {'reason': 'Check'}, draft['id'], h.detail(draft)['workspace']['revision'])
    runs, turns = Runs(h, draft, job['id']), h.snapshot(draft)['fairness_history']
    assert [runs.read(name) for name in runs.paths] == [(200, 'current')] * 2
    path = '/api/fairness/goals?workspace_id=' + draft['id']
    balance = runs.client.get(path)
    assert balance.json()['schedule']['fresh'] is True

    h.publish(old)

    assert h.snapshot(draft)['fairness_history'] != turns
    assert [runs.read(name) for name in runs.paths] == [(200, 'revalidation_required')] * 2
    balance = runs.client.get(path, headers={'If-None-Match': balance.headers['etag']})
    assert balance.status_code == 200 and balance.json()['schedule']['fresh'] is False


def during_the_next_read(monkeypatch, change):
    """Commit the change after the list has read its first rows and before it works out what the runs depend on."""
    real, waiting = job_reads.currency_stamp, [change]

    def stamp(*args):
        while waiting:
            waiting.pop()()
        return real(*args)
    monkeypatch.setattr(job_reads, 'currency_stamp', stamp)


@pytest.mark.parametrize('listed', ['rota', 'department'])
@pytest.mark.parametrize('backend', DATABASES)
def test_an_edit_during_a_read_is_not_missed_by_the_next(cp_sat_engine, backend, listed, monkeypatch):
    h = cp_sat_engine
    first, second, job_id, person = finished_run(h)
    runs, now = Runs(h, second, job_id), h.detail(second)['workspace']
    during_the_next_read(monkeypatch, lambda: h.shift(now, start='2026-10-11T09:00:00' + ZONE,
                                                      end='2026-10-11T13:00:00' + ZONE, people=[person]))
    during = runs.client.get(runs.paths[listed])
    assert during.status_code == 200
    runs.shown[listed] = during

    assert runs.read(listed)[1] == 'revalidation_required'


@pytest.mark.parametrize('backend', DATABASES)
def test_a_publication_during_a_read_is_not_missed_by_the_next(cp_sat_engine, backend, monkeypatch):
    """A draft keeps its captured score weights, a published rota shows the department's."""
    h = cp_sat_engine
    draft = add_session(h, h.workspace(), '2026-10-05T08:00:00', '2026-10-05T12:00:00', [h.seed['people'][0]])['workspace']
    change_scoring(h)
    approved = h.lifecycle(h.lifecycle(draft, 'submit')['workspace'], 'approve', 'approver')['workspace']
    client, path = h.client('coordinator'), '/api/jobs?workspace_id=' + draft['id']
    before = client.get(path).json()['generation_defaults']
    during_the_next_read(monkeypatch, lambda: h.lifecycle(approved, 'publish'))
    during = client.get(path)

    after = client.get(path, headers={'If-None-Match': during.headers['etag']})
    shown = (during if after.status_code == 304 else after).json()
    assert shown == client.get(path).json() and shown['generation_defaults'] != before


@pytest.mark.parametrize('change', CHANGES)
@pytest.mark.parametrize('backend', DATABASES)
def test_apply_checks_an_older_run_against_the_current_rota_first(cp_sat_engine, backend, change):
    h = cp_sat_engine
    first, second, job_id, person = finished_run(h)
    if change == 'a new baseline':
        change_scoring(h)
    planned_from = h.snapshot(second)
    make(h, change, first, second, person)
    before = h.snapshot(second)
    assert before['fingerprint'] != planned_from['fingerprint']

    reply = h.command('coordinator', 'generation.apply', {'workspace_id': second['id'], 'job_id': job_id,
        'reason': 'Apply a run from before the change'}, second['id'], h.detail(second)['workspace']['revision'])

    receipt = reply['reconciliation']
    assert receipt['source_fingerprint'] == planned_from['fingerprint']
    assert receipt['prepared_fingerprint'] == before['fingerprint'] and receipt['validation_current'] is True
    if change == 'a new baseline':
        # The person is still free, so the same check against the new baseline lets the placement through.
        assert receipt['status'] == 'applied' and receipt['addition_indexes'] == [0]
        work(h)  # As after every Apply, the worker checks the saved rota.
        checked = h.detail(second)['workspace']
        assert checked['validation']['valid'] and checked['validation_current'] is True
        return
    # The placement would double-book the person or break the rest rule: the run stays a proposal, nothing is written.
    assert reply['proposal_retained'] is True and receipt['addition_indexes'] == receipt['removal_indexes'] == []
    assert h.snapshot(second) == before
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Job, job_id).status == 'succeeded'
