"""One-time planner notices for in-force pre-#4592 published rotas with an unapplied mandatory limit (#4619)."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import copy
from datetime import date, timedelta

import pytest
from sqlalchemy import event, func, select, text

from apps.api import models as m, publication_rules, workspace_baselines
from apps.api.db import transaction
from apps.api.services import published_limit_notices as notices
from apps.worker import main as worker
from packages.domain import supervision_continuity
from packages.domain.time import aware
from .clock_support import freeze_clock
from .test_blank_strength_stored import numbered
from .test_cover_lead_alerts import reopen
from .test_todays_lists import FRIDAY, SATURDAY, add_entry, known_entry, step, worked
from .test_todays_lists_published import publish
from .unit_seed import SqliteScenarioPool

FUTURE_NOW = aware('2026-10-01T09:00:00Z')  # strictly before 2026-10-04..2026-10-11
IN_FORCE_NOW = aware('2026-10-06T09:00:00Z')  # rota covers 2026-10-04..2026-10-11
PAST_NOW = aware('2026-10-19T09:00:00Z')


@pytest.fixture(scope='module')
def _limit_notices_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(tmp_path_factory.mktemp('published-limit-notices'), template_path, seed)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(_limit_notices_pool):
    yield _limit_notices_pool.prepare_test()


@contextmanager
def pre_4592(monkeypatch):
    """Simulate a build before #4592 (manual-core-77, without bind_todays_lists or checked_lists)."""
    with numbered(monkeypatch, 'manual-core-77', 'cp-sat-77', 'bounded-greedy-55') as older:
        older.setattr(workspace_baselines, 'bind_todays_lists', lambda data, lists: None)
        older.setattr(supervision_continuity, '_trainee_ranks', lambda data, policy: data)
        older.setattr(publication_rules, 'moved_lists', lambda *args: None)
        older.setattr(publication_rules, 'bind_checked_lists', lambda *args, **more: None)
        yield older


def make_limit(h, scope, *, rule=None, severity='mandatory'):
    return h.policy(rule or {'kind': 'max_consecutive_days', 'maximum': 1}, scope, severity=severity)


def stored_evidence(h, workspace_id):
    """Complete stored rota and publication evidence: must remain identical before and after."""
    with transaction(h.app.state.engine) as db:
        pub = db.scalar(select(m.Publication).where(m.Publication.workspace_id == workspace_id))
        ws = db.get(m.Workspace, workspace_id)
        shifts = [(s.id, s.start, s.end, s.location_id, s.cancelled, s.revision)
                  for s in db.scalars(select(m.Shift).where(m.Shift.workspace_id == workspace_id).order_by(m.Shift.id))]
        assignments = [(a.id, a.shift_id, a.person_id, a.start, a.end, a.revision)
                       for a in db.scalars(select(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id)
                                           .where(m.Shift.workspace_id == workspace_id).order_by(m.Assignment.id))]
        return {
            'pub_id': pub.id, 'pub_rev': pub.revision, 'pub_current': pub.current,
            'pub_until': pub.effective_until, 'pub_fp': pub.fingerprint,
            'pub_snapshot': copy.deepcopy(pub.snapshot), 'pub_validation': copy.deepcopy(pub.validation),
            'ws_status': ws.status, 'ws_rev': ws.revision, 'ws_content_rev': ws.content_revision,
            'ws_validation': copy.deepcopy(ws.validation),
            'shifts': shifts, 'assignments': assignments,
        }


def run_check(h):
    """Trigger the one-time worker check and dispatch resulting inbox notices."""
    engine = h.app.state.engine
    worker._published_limit_notices_progress.pop(engine, None)
    worker._published_limit_notices_due[engine] = 0
    told = worker.tell_published_limit_notices(engine)
    with transaction(engine, write=True) as db:
        worker.dispatch_batch(db)
    return told


def planner_notes(h, role='coordinator'):
    return [item for item in h.get(role, '/api/notifications')['notifications']
            if 'mandatory limit was not applied' in item['title']]


def publish_broken(h, monkeypatch, kind, *, days=(FRIDAY, SATURDAY), severity='mandatory',
                   rota_name='Synthetic published rota', rule_body=None,
                   start='2026-10-04', end='2026-10-11'):
    """Create a draft, apply a later list change of `kind`, and publish under the pre-#4592 build."""
    with pre_4592(monkeypatch):
        if kind in ('date set', 'clinic tag', 'area', 'reopened rank'):
            scope, enter, _ = known_entry(h, kind)
            rule = make_limit(h, scope, rule=rule_body, severity=severity)
            draft = worked(h, days=days, rota=h.workspace(rota_name, start=start, end=end))
            enter()
        elif kind in ('new rank', 'skill'):
            draft = worked(h, days=days, rota=h.workspace(rota_name, start=start, end=end))
            scope = add_entry(h, 'rank' if kind == 'new rank' else 'skill')
            rule = make_limit(h, scope, rule=rule_body, severity=severity)
        else:
            raise ValueError(kind)
        published = publish(h, draft)
    return published, rule


def publish_many_broken(h, monkeypatch, specs):
    """Publish several pre-#4592 rotas that all share one late-added rank limit.

    `specs` is a list of `(rota_name, start, end, days)` tuples.
    """
    with pre_4592(monkeypatch):
        drafts = [worked(h, days=days, rota=h.workspace(name, start=start, end=end))
                  for name, start, end, days in specs]
        scope = add_entry(h, 'rank')
        rule = make_limit(h, scope)
        published = [publish(h, draft) for draft in drafts]
    return published, rule


@pytest.mark.parametrize('kind', ['date set', 'clinic tag', 'area', 'new rank', 'reopened rank', 'skill'])
def test_each_list_kind_is_named_once_without_changing_evidence(h, monkeypatch, kind):
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    published, rule = publish_broken(h, monkeypatch, kind)
    before = stored_evidence(h, published['id'])
    person_name = next(row['display_name'] for row in h.get('admin', '/api/catalogues?include=people')['people']
                       if row['id'] == h.seed['people'][0])

    assert run_check(h) == 1
    # A restart or second pass never sends it again.
    assert run_check(h) == 0

    [note] = planner_notes(h, 'coordinator')
    assert 'Synthetic published rota' in note['title']
    assert rule['name'] in note['message']
    assert person_name in note['message']
    assert 'Fri 09 Oct 2026–Sat 10 Oct 2026' in note['message']
    assert 'Published duties have not changed.' in note['message']
    assert note['link']['publication_id'] == before['pub_id']
    assert note['link']['workspace_id'] == published['id']

    # Non-planners never see it.
    assert planner_notes(h, 'staff') == []
    assert planner_notes(h, 'approver') == []

    # Even after acknowledging/reading the notice, another worker pass never repeats it.
    h.command('coordinator', 'notification.ack', {'reason': 'Reviewed'}, note['id'], note['revision'])
    assert run_check(h) == 0
    assert len(planner_notes(h, 'coordinator')) == 1

    # Stored rota and publication evidence are untouched.
    assert stored_evidence(h, published['id']) == before


@pytest.mark.parametrize('kind', ['date set', 'clinic tag', 'area', 'new rank'])
def test_a_published_rota_that_breaks_nothing_is_not_named(h, monkeypatch, kind):
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    published, _ = publish_broken(h, monkeypatch, kind, days=(FRIDAY,))  # 1 day only -> limit of 1 not broken
    before = stored_evidence(h, published['id'])

    assert run_check(h) == 0
    assert planner_notes(h, 'coordinator') == []
    assert stored_evidence(h, published['id']) == before


@pytest.mark.parametrize('how', ['ended', 'trimmed'])
def test_past_published_rota_is_not_named(h, monkeypatch, how):
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    published, _ = publish_broken(h, monkeypatch, 'new rank')
    if how == 'ended':
        freeze_clock(monkeypatch, lambda: PAST_NOW)
        reopen(h, 'coordinator')
    else:
        with transaction(h.app.state.engine, write=True) as db:
            pub = db.scalar(select(m.Publication).where(m.Publication.workspace_id == published['id']))
            pub.effective_until = date(2026, 10, 6)  # equal to IN_FORCE_NOW local date -> no longer in force
    before = stored_evidence(h, published['id'])

    assert run_check(h) == 0
    assert planner_notes(h, 'coordinator') == []
    assert stored_evidence(h, published['id']) == before


def test_weekly_workload_limit_names_rota_limit_person_and_worked_days(h, monkeypatch):
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    published, rule = publish_broken(h, monkeypatch, 'date set',
                                     rule_body={'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
    person_name = next(row['display_name'] for row in h.get('admin', '/api/catalogues?include=people')['people']
                       if row['id'] == h.seed['people'][0])
    before = stored_evidence(h, published['id'])

    assert run_check(h) == 1
    assert run_check(h) == 0
    [note] = planner_notes(h, 'coordinator')
    assert 'Synthetic published rota' in note['title']
    assert rule['name'] in note['message']
    assert person_name in note['message']
    assert 'Fri 09 Oct 2026–Sat 10 Oct 2026' in note['message']
    assert stored_evidence(h, published['id']) == before


def test_post_4592_published_rota_is_not_named_after_later_list_change(h, monkeypatch):
    """A rota published on the repaired build is not retroactively flagged when a list changes after publishing."""
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    scope, enter, _ = known_entry(h, 'date set')
    make_limit(h, scope)
    published = publish(h, worked(h))  # published on current manual-core-127 with no holiday yet
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW + timedelta(hours=1))
    enter()  # holiday added AFTER publication

    assert run_check(h) == 0
    assert planner_notes(h, 'coordinator') == []


def test_pre_4592_rota_with_only_post_publication_list_change_is_not_named(h, monkeypatch):
    """If the list only changed AFTER publication, it was not an unapplied change when the rota was published."""
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    with pre_4592(monkeypatch):
        scope, enter, _ = known_entry(h, 'area')
        make_limit(h, scope)
        published = publish(h, worked(h))  # room was NOT in the area yet at publish time
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW + timedelta(hours=2))
    enter()  # room moved into the area AFTER publication
    before = stored_evidence(h, published['id'])

    assert run_check(h) == 0
    assert planner_notes(h, 'coordinator') == []
    assert stored_evidence(h, published['id']) == before


def test_advisory_limit_is_not_named(h, monkeypatch):
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    publish_broken(h, monkeypatch, 'date set', severity='advisory')

    assert run_check(h) == 0
    assert planner_notes(h, 'coordinator') == []


def test_already_acknowledged_mandatory_breach_is_not_named(h, monkeypatch):
    """A mandatory breach that was already known and acknowledged on the draft's own lists is not reported again."""
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    with pre_4592(monkeypatch):
        scope, _, _ = known_entry(h, 'date set', joined=True)
        make_limit(h, scope)
        # Also make an unrelated list change so _changed_lists is non-empty.
        other_scope, other_enter, _ = known_entry(h, 'clinic tag')
        draft = worked(h)
        other_enter()
        causes = h.get('coordinator', f"/api/workspaces/{draft['id']}/fix-list")['causes']
        must = [cause for cause in causes if cause['level'] == 'must']
        assert len(must) == 1
        draft = h.command('coordinator', 'workspace.submit', {
            'reason': 'Reviewed', 'acknowledgements': [{'cause_id': must[0]['id'], 'reason': 'Accepted gap'}]},
            draft['id'], h.detail(draft)['workspace']['revision'])['workspace']
        draft = h.command('approver', 'workspace.approve', {
            'reason': 'Approved gap', 'decisions': [{'item_id': must[0]['id'], 'kind': 'gap', 'accept': True, 'reason': 'Accepted'}]},
            draft['id'], h.detail(draft)['workspace']['revision'])['workspace']
        assert step(h, draft, 'publish') == 'accepted'

    assert run_check(h) == 0
    assert planner_notes(h, 'coordinator') == []


def test_future_published_rota_is_named_while_past_rota_is_not(h, monkeypatch):
    """A published rota starting in the future (`starts_on > today`) IS active/in-force and MUST notify planners
    before upcoming unsafe shifts begin, whereas a past rota (`until <= today`) is NOT notified."""
    freeze_clock(monkeypatch, lambda: aware('2026-09-22T09:00:00Z'))
    past_days = (
        ('2026-09-25T08:00:00+02:00', '2026-09-25T16:00:00+02:00'),
        ('2026-09-26T08:00:00+02:00', '2026-09-26T16:00:00+02:00'),
    )
    [past_pub_ws, future_pub_ws], _ = publish_many_broken(h, monkeypatch, [
        ('Synthetic past rota', '2026-09-20', '2026-09-27', past_days),
        ('Synthetic future rota', '2026-10-04', '2026-10-11', (FRIDAY, SATURDAY)),
    ])

    freeze_clock(monkeypatch, lambda: FUTURE_NOW)  # 2026-10-01: past ended 2026-09-27, future starts 2026-10-04
    reopen(h, 'coordinator')
    with transaction(h.app.state.engine) as db:
        past_pub = db.scalar(select(m.Publication).where(m.Publication.workspace_id == past_pub_ws['id']))
        future_pub = db.scalar(select(m.Publication).where(m.Publication.workspace_id == future_pub_ws['id']))
        assert past_pub.ends_on <= FUTURE_NOW.date()
        assert future_pub.starts_on > FUTURE_NOW.date()

    past_before = stored_evidence(h, past_pub_ws['id'])
    future_before = stored_evidence(h, future_pub_ws['id'])

    assert run_check(h) == 1
    assert run_check(h) == 0
    [note] = planner_notes(h, 'coordinator')
    assert 'Synthetic future rota' in note['title']
    assert note['link']['workspace_id'] == future_pub_ws['id']
    assert stored_evidence(h, past_pub_ws['id']) == past_before
    assert stored_evidence(h, future_pub_ws['id']) == future_before


def test_batched_history_reads_and_single_outbox_write_per_org(h, monkeypatch):
    """DefinitionHistory is batched once per organisation and outbox inserts use one write transaction per org."""
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    week2 = (
        ('2026-10-16T08:00:00+02:00', '2026-10-16T16:00:00+02:00'),
        ('2026-10-17T08:00:00+02:00', '2026-10-17T16:00:00+02:00'),
    )
    week3 = (
        ('2026-10-23T08:00:00+02:00', '2026-10-23T16:00:00+02:00'),
        ('2026-10-24T08:00:00+02:00', '2026-10-24T16:00:00+02:00'),
    )
    published, _ = publish_many_broken(h, monkeypatch, [
        ('Synthetic batch rota 1', '2026-10-04', '2026-10-11', (FRIDAY, SATURDAY)),
        ('Synthetic batch rota 2', '2026-10-11', '2026-10-18', week2),
        ('Synthetic batch rota 3', '2026-10-18', '2026-10-25', week3),
    ])
    engine = h.app.state.engine
    history_queries = []
    write_calls = []
    real_retry_write = worker.retry_write

    def count_sql(conn, cursor, statement, parameters, context, executemany):
        if 'definition_history' in statement.lower() and 'scheduling_fact' not in repr(parameters):
            history_queries.append(statement)

    def counted_write(*args, **kwargs):
        write_calls.append(1)
        return real_retry_write(*args, **kwargs)

    event.listen(engine, 'before_cursor_execute', count_sql)
    monkeypatch.setattr(worker, 'retry_write', counted_write)
    try:
        worker._published_limit_notices_progress.pop(engine, None)
        worker._published_limit_notices_due[engine] = 0
        # Without the time budget, which has its own test: a slow machine would end this pass after the first rota.
        assert worker.tell_published_limit_notices(engine, budget_seconds=float('inf')) == 3
    finally:
        event.remove(engine, 'before_cursor_execute', count_sql)

    # Batched once per org (2 DefinitionHistory queries for 1 chunk), not 2 * 3 = 6.
    assert len(history_queries) <= 2, f'Expected batched history reads, saw {len(history_queries)}'
    # One batched retry_write transaction for all 3 outbox inserts in the org.
    assert len(write_calls) == 1
    assert worker._published_limit_notices_due[engine] is None

    with transaction(engine, write=True) as db:
        worker.dispatch_batch(db)
    notes = planner_notes(h, 'coordinator')
    assert len(notes) == 3
    assert {note['link']['workspace_id'] for note in notes} == {ws['id'] for ws in published}


def test_bounded_slicing_resumes_across_ticks_and_notifies_each_once(h, monkeypatch):
    """Bounded per-tick publication limits resume cleanly via the per-engine cursor across publications and orgs."""
    from apps.api.auth import PASSWORDS
    from .conftest import TEST_PASSWORD
    from .test_organisation_isolation import second_organisation

    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    week2 = (
        ('2026-10-16T08:00:00+02:00', '2026-10-16T16:00:00+02:00'),
        ('2026-10-17T08:00:00+02:00', '2026-10-17T16:00:00+02:00'),
    )
    week3 = (
        ('2026-10-23T08:00:00+02:00', '2026-10-23T16:00:00+02:00'),
        ('2026-10-24T08:00:00+02:00', '2026-10-24T16:00:00+02:00'),
    )
    week4_clean = (
        ('2026-10-30T08:00:00+02:00', '2026-10-30T16:00:00+02:00'),  # 1 day only -> clean, must still advance cursor
    )
    published, _ = publish_many_broken(h, monkeypatch, [
        ('Synthetic slice rota 1', '2026-10-04', '2026-10-11', (FRIDAY, SATURDAY)),
        ('Synthetic slice rota 2', '2026-10-11', '2026-10-18', week2),
        ('Synthetic slice rota 3', '2026-10-18', '2026-10-25', week3),
        ('Synthetic slice clean rota', '2026-10-25', '2026-11-01', week4_clean),
    ])
    broken_ids = {ws['id'] for ws in published[:3]}
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))

    worker._published_limit_notices_progress.pop(engine, None)
    worker._published_limit_notices_due[engine] = 0

    ticks = []
    for _ in range(10):
        ticks.append(worker.tell_published_limit_notices(engine, limit=2))
        if worker._published_limit_notices_due[engine] is None:
            break
    else:
        pytest.fail('Bounded slicing did not complete within 10 ticks')

    # With 4 candidate publications in Org A + Org B and limit=2, scanning must span multiple ticks.
    assert len(ticks) >= 2
    assert max(ticks) <= 2
    assert sum(ticks) == 3
    assert worker._published_limit_notices_due[engine] is None
    assert engine not in worker._published_limit_notices_progress

    # Once done, subsequent ticks do nothing.
    assert worker.tell_published_limit_notices(engine, limit=2) == 0

    with transaction(engine, write=True) as db:
        worker.dispatch_batch(db)
    notes = planner_notes(h, 'coordinator')
    assert len(notes) == 3
    assert {note['link']['workspace_id'] for note in notes} == broken_ids
    assert planner_notes(h, 'b_coordinator') == []


def test_time_bounded_slicing_resumes_across_ticks(h, monkeypatch):
    """When the wall-time budget expires mid-organisation, scanning pauses and resumes on the next tick."""
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    week2 = (
        ('2026-10-16T08:00:00+02:00', '2026-10-16T16:00:00+02:00'),
        ('2026-10-17T08:00:00+02:00', '2026-10-17T16:00:00+02:00'),
    )
    published, _ = publish_many_broken(h, monkeypatch, [
        ('Synthetic timed rota 1', '2026-10-04', '2026-10-11', (FRIDAY, SATURDAY)),
        ('Synthetic timed rota 2', '2026-10-11', '2026-10-18', week2),
    ])
    engine = h.app.state.engine
    worker._published_limit_notices_progress.pop(engine, None)
    worker._published_limit_notices_due[engine] = 0

    # budget_seconds=0 lets 1 publication evaluate per tick before yielding back to housekeeping.
    assert worker.tell_published_limit_notices(engine, limit=20, budget_seconds=0) == 1
    assert worker._published_limit_notices_due[engine] == 0
    assert engine in worker._published_limit_notices_progress

    assert worker.tell_published_limit_notices(engine, limit=20, budget_seconds=0) == 1
    assert worker._published_limit_notices_due[engine] is None
    assert engine not in worker._published_limit_notices_progress
    assert worker.tell_published_limit_notices(engine, limit=20, budget_seconds=0) == 0

    with transaction(engine, write=True) as db:
        worker.dispatch_batch(db)
    notes = planner_notes(h, 'coordinator')
    assert len(notes) == 2
    assert {note['link']['workspace_id'] for note in notes} == {ws['id'] for ws in published}


@pytest.mark.parametrize('database', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)])
def test_a_rota_whose_check_failed_is_checked_again_until_it_is_named(request, monkeypatch, database):
    """One error must never leave a broken limit unsaid, nor hide the rotas checked after it."""
    h = request.getfixturevalue('h' if database == 'sqlite' else 'pg')
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    published, _ = publish_many_broken(h, monkeypatch, [
        ('Synthetic failing rota 1', '2026-10-04', '2026-10-11', (FRIDAY, SATURDAY)),
        ('Synthetic failing rota 2', '2026-10-11', '2026-10-18', (
            ('2026-10-16T08:00:00+02:00', '2026-10-16T16:00:00+02:00'),
            ('2026-10-17T08:00:00+02:00', '2026-10-17T16:00:00+02:00'))),
    ])
    engine = h.app.state.engine
    check, checked, failing = notices._missed_for_publication, [], True

    def failing_first(db, publication, *args, **kwargs):
        checked.append(publication.id)
        if failing and publication.id == checked[0]:
            db.execute(text('SELECT 1 / 0'))  # PostgreSQL refuses every later read of this transaction
            raise RuntimeError('Synthetic fault of one rota')
        return check(db, publication, *args, **kwargs)
    monkeypatch.setattr(notices, '_missed_for_publication', failing_first)
    now = worker.time.monotonic()
    monkeypatch.setattr(worker.time, 'monotonic', lambda: now)
    worker._published_limit_notices_progress.pop(engine, None)
    worker._published_limit_notices_due[engine] = 0

    def ticks():
        return [worker.tell_published_limit_notices(engine) for _ in range(4)]
    assert sum(ticks()) == 1  # the rota after the failing one
    first, second = checked
    now += worker.PUBLISHED_LIMIT_NOTICE_SECONDS
    assert sum(ticks()) == 0
    assert checked == [first, second, first]  # the failing one alone, once in each wait
    failing = False
    now += worker.PUBLISHED_LIMIT_NOTICE_SECONDS
    assert sum(ticks()) == 1
    assert checked == [first, second, first, first]
    assert worker._published_limit_notices_due[engine] is None
    assert engine not in worker._published_limit_notices_progress

    with transaction(engine, write=True) as db:
        worker.dispatch_batch(db)
    assert sorted(note['link']['workspace_id'] for note in planner_notes(h)) == sorted(ws['id'] for ws in published)


def test_an_organisation_whose_check_fails_holds_up_no_other_and_is_checked_again(h, monkeypatch):
    from apps.api.auth import PASSWORDS
    from .conftest import TEST_PASSWORD
    from .test_organisation_isolation import second_organisation

    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    publish_broken(h, monkeypatch, 'new rank')
    engine, own = h.app.state.engine, h.seed['organisation_id']
    with transaction(engine, write=True) as db:
        second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
        other = db.scalar(select(m.Organisation.id).where(m.Organisation.id != own))
    monkeypatch.setattr(notices, 'organisations_to_check', lambda db: [other, own])
    check, checked, failing = notices.missed_limits_slice, [], True

    def failing_other(db, organisation_id, *args, **kwargs):
        checked.append(organisation_id)
        if failing and organisation_id == other:
            raise RuntimeError('Synthetic fault of one organisation')
        return check(db, organisation_id, *args, **kwargs)
    monkeypatch.setattr(notices, 'missed_limits_slice', failing_other)
    now = worker.time.monotonic()
    monkeypatch.setattr(worker.time, 'monotonic', lambda: now)
    worker._published_limit_notices_progress.pop(engine, None)
    worker._published_limit_notices_due[engine] = 0

    assert worker.tell_published_limit_notices(engine) == 1
    assert worker.tell_published_limit_notices(engine) == 0
    assert checked == [other, own]
    failing = False
    now += worker.PUBLISHED_LIMIT_NOTICE_SECONDS
    assert worker.tell_published_limit_notices(engine) == 0
    assert checked == [other, own, other]
    assert worker._published_limit_notices_due[engine] is None


def test_notice_waits_after_worker_start(h, monkeypatch):
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    publish_broken(h, monkeypatch, 'clinic tag')
    engine = h.app.state.engine
    worker._published_limit_notices_progress.pop(engine, None)
    worker._published_limit_notices_due.pop(engine, None)
    assert worker.tell_published_limit_notices(engine) == 0
    now = worker.time.monotonic()
    monkeypatch.setattr(worker.time, 'monotonic', lambda: now + worker.PUBLISHED_LIMIT_NOTICE_SECONDS + 1)
    assert worker.tell_published_limit_notices(engine) == 1
    assert worker._published_limit_notices_due[engine] is None


def test_multi_tenant_isolation(h, monkeypatch):
    """Org B's coordinator never sees Org A's published-limit notice."""
    from apps.api.auth import PASSWORDS
    from .conftest import TEST_PASSWORD
    from .test_organisation_isolation import second_organisation

    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    publish_broken(h, monkeypatch, 'new rank')
    with transaction(h.app.state.engine, write=True) as db:
        second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))

    assert run_check(h) == 1
    # Dispatch Org B as well to be sure nothing was queued for it.
    with transaction(h.app.state.engine, write=True) as db:
        worker.dispatch_batch(db)
    assert len(planner_notes(h, 'coordinator')) == 1
    assert planner_notes(h, 'b_coordinator') == []


def test_former_staff_privacy_anonymises_named_person(h, monkeypatch):
    from .test_current_label_in_answers import leave

    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    publish_broken(h, monkeypatch, 'new rank')
    person_id = h.seed['people'][0]
    original_name = next(row['display_name'] for row in h.get('admin', '/api/catalogues?include=people')['people']
                         if row['id'] == person_id)
    assert run_check(h) == 1
    [before] = planner_notes(h, 'coordinator')
    assert original_name in before['message']

    label = leave(h, person_id)
    [after] = planner_notes(h, 'coordinator')
    assert original_name not in after['message']
    assert label in after['message']


@pytest.mark.postgres
def test_two_workers_name_a_broken_rota_once(pg, monkeypatch):
    freeze_clock(monkeypatch, lambda: IN_FORCE_NOW)
    published, _ = publish_broken(pg, monkeypatch, 'date set')
    engine = pg.app.state.engine
    with transaction(engine) as db:
        found = notices.missed_limits(db, pg.seed['organisation_id'], IN_FORCE_NOW)
    assert len(found) == 1

    def tell(_):
        with transaction(engine, write=True) as db:
            return notices.tell_missed_batch(db, found)

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(tell, range(2))) == [0, 1]
    with transaction(engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Outbox).where(
            m.Outbox.event_key == notices.event_key(
                db.scalar(select(m.Publication.id).where(m.Publication.workspace_id == published['id']))))) == 1
