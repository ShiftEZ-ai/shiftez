"""After each pass of the background worker no remembered answer is out of date (see cache_freshness.py).

The worker writes without a request, some of it with statements the ORM never sees, and pages learn of it only by asking
again. Each test queues real work and runs the worker's own entry point. A recurring series is only extended by the commands
series.expand and series.reconcile, which test_command_freshness_rotas.py covers: the worker has no job for it."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain import time as domain_time
from .api_command_cases import CASES, REASON, at
from .api_command_sweep import request_body
from .api_refusal_sweep import headers, prepared  # noqa: F401
from .cache_freshness import Freshness, clock_at, empty, revisions_rise
from .command_freshness import worlds  # noqa: F401
from .governance_support import swap_automation
from .outbox_support import process_one_after_undo

EACH_DATABASE = pytest.mark.parametrize('worlds', ['sqlite', pytest.param('postgres', marks=pytest.mark.postgres)], indirect=True)
SQLITE = pytest.mark.parametrize('worlds', ['sqlite'], indirect=True)


class Work:
    """One world whose request `case` queues work, and its worker."""

    def __init__(self, prepared, build):  # noqa: F811
        self.world, self.change = prepared(CASES[build] if isinstance(build, str) else build, *([build] if isinstance(build, str) else []))
        self.kind = build
        self.h = self.world.setup
        empty(self.world)
        self.freshness = Freshness(self.world)

    def send(self):
        client = self.world.client(self.change.role)
        reply = client.post('/api/commands', headers=headers(self.world, client), json=request_body(self.kind, self.change))
        assert reply.status_code < 300, reply.text
        return reply.json()

    def step(self, what, change):
        def watched():
            with revisions_rise(self.world, what):
                return change()
        return self.freshness.after(watched, what)

    def drain(self, limit=12):
        """Run the worker until it has nothing left to do, comparing after each pass. Returns the number of passes."""
        for number in range(1, limit + 1):
            if not self.step(f'worker pass {number}', lambda: process_one_after_undo(self.world.owner, settings=self.h.settings)):
                return number
        raise AssertionError(f'the worker still had work after {limit} passes')

    def jobs(self):
        with transaction(self.world.owner) as db:
            return {job.kind: job.status for job in db.scalars(select(m.Job).order_by(m.Job.created_at, m.Job.id))}


class Nothing:
    patches, environ = (), {}


@EACH_DATABASE
def test_a_run_is_applied_by_the_worker(prepared):  # noqa: F811
    """A sequence of linked drafts: the worker finds each proposal and applies it."""
    work = Work(prepared, 'generation.sequence.start')
    work.step('the start', work.send)
    work.drain(20)
    with transaction(work.world.owner) as db:
        applied = db.scalars(select(m.Job.status).where(m.Job.kind == 'generation')).all()
        placed = db.scalars(select(m.Assignment.source).where(m.Assignment.source == 'auto_schedule')).all()
    assert applied == ['applied', 'applied'] and placed, 'the worker applied nothing: this test proves nothing now'


@EACH_DATABASE
def test_two_drafts_are_merged_by_the_worker(prepared):  # noqa: F811
    work = Work(prepared, 'workspace.merge.apply')
    work.step('the request', work.send)
    work.drain()
    assert work.jobs()['merge_apply'] == 'succeeded'


@EACH_DATABASE
def test_a_check_is_stored_by_the_worker(prepared):  # noqa: F811
    """A check changes what a rota's pages say, and no revision."""
    work = Work(prepared, 'workspace.validate')
    work.h.command('coordinator', 'availability.record', {'person_id': work.h.seed['people'][0], 'kind': 'recorded_leave',
        'leave_type': 'Annual leave', 'start': at(4, '00:00'), 'end': at(4, '18:00'), 'private_reason': 'Synthetic leave'})
    draft = work.h.shift(work.h.workspace('Synthetic unchecked draft', '2026-10-18', '2026-10-25'), at(19), at(19, '12:00'))['workspace']
    work.freshness.targets = work.freshness._targets()
    work.step('the request', lambda: work.h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'validation'},
                                                    revision=draft['revision']))
    work.drain()
    assert work.jobs()['validation'] == 'succeeded'


@EACH_DATABASE
def test_a_swap_is_prepared_and_published_automatically(prepared):  # noqa: F811
    """The department agrees that consent prepares the change and that an approval publishes it, without a planner."""
    work = Work(prepared, 'swap.confirm')
    h = work.h
    swap_automation(h, prepare=True, publish=True)
    confirmed = work.step('the consent', work.send)['swap']
    work.drain()
    with transaction(work.world.owner) as db:
        change = db.get(m.Workspace, db.get(m.SwapRequest, confirmed['id']).workspace_id)
        change = {'id': change.id, 'revision': change.revision, 'status': change.status}
    assert change['status'] == 'submitted'
    work.freshness.targets = work.freshness._targets()
    work.freshness.known = None
    work.step('the approval', lambda: h.lifecycle(change, 'approve', 'approver'))
    work.drain()
    with transaction(work.world.owner) as db:
        assert db.get(m.Workspace, change['id']).status == 'published'


@SQLITE
def test_sessions_are_closed_before_a_run(prepared):  # noqa: F811
    """Starting a run closes the sessions whose usual people are all away, by the department's rule."""
    work = Work(prepared, 'workspace.reconcile_closures')
    row = work.change.row
    created = work.step('the start of the run', lambda: work.h.command('coordinator', 'job.create',
        {'workspace_id': row['id'], 'kind': 'generation'}, revision=work.h.detail(row)['workspace']['revision']))
    assert created['auto_closed_shift_ids']
    work.drain()


@SQLITE
def test_the_audience_of_an_open_offer_is_worked_out(prepared):  # noqa: F811
    """The worker decides who sees an open swap offer and tells them."""
    from .test_staff_swaps import _build_source_pair
    work = Work(prepared, lambda h: Nothing())
    h = work.h
    publication, first, _, _ = _build_source_pair(h)
    work.freshness.targets = work.freshness._targets()
    work.step('the offer', lambda: h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': first,
        'reason': REASON, 'expires_at': (m.now() + timedelta(hours=6)).isoformat()}))
    work.drain()
    assert work.jobs()['swap_audience'] == 'succeeded'
    # Nobody answers. Its expiry is no write at all: only the clock passes it.
    with clock_at(domain_time.now() + timedelta(hours=7)) as later:
        problems = work.freshness.compare(later)
    assert not problems, '\n'.join(problems)


@SQLITE
def test_an_unused_bulk_draft_expires(prepared):  # noqa: F811
    work = Work(prepared, 'bulk.stage')
    work.send()
    work.freshness.warm()
    with transaction(work.world.owner, write=True) as db:
        row = db.scalar(select(m.BulkStaged))
        row.expires_at = m.now() - timedelta(minutes=1)
    from apps.api.services import bulk_staged

    def expire():
        with transaction(work.world.owner, write=True) as db:
            assert bulk_staged.expire(db) == 1
    work.step('the expiry', expire)


@SQLITE
def test_background_warming_keeps_current_answers(prepared):  # noqa: F811
    """The warmer stores answers before anyone asks: they are the ones a cold read gives."""
    from apps.api.services.read_projection_warming import warm_one
    work = Work(prepared, lambda h: Nothing())
    h = work.h
    draft = h.shift(h.workspace())['workspace']
    work.freshness.targets = work.freshness._targets()
    work.freshness.warm()

    def edit_and_warm():
        h.shift(h.detail(draft)['workspace'], at(5), at(5, '12:00'))
        warmed = 0
        while warm_one(work.world.owner, settings=h.settings):
            warmed += 1
            assert warmed < 20
        assert warmed
    work.step('an edit and the warmer', edit_and_warm)
