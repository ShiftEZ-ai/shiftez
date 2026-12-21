"""The off-writer catalogue preview returns the same full reply as a fresh on-writer build at the pinned instant.

The route reads a before baseline outside the writer, pins one clock instant under the writer, copies the proposed
inputs and builds the proposed snapshots after the writer is released. The oracle here does all of it in one
writer transaction at that same instant. It builds every snapshot with the default builder inside the trial
savepoint, so no captured rows, shared inputs or replayed tables are involved. Concurrent saves during the build and
stale refusals are covered in tests/test_catalogue_preview_concurrency.py.
"""
import json
import pickle
import traceback
from datetime import timedelta

import pytest
from sqlalchemy import select, text

from apps.api import models as m, snapshots
from apps.api.db import bind_organisation, transaction
from apps.api.services import catalogue_preview as preview_service
from apps.api.services.schedule import LIVE
from .clock_support import freeze_clock
from .test_catalogue_preview import (
    _build_grant_lifecycle_fixture, _build_person_lifecycle_fixture, _build_rank_cover_fixture, change, preview,
)
from .test_contact_preview_perf import change as person_change
from .test_events import event, event_type, repeat
from .test_resources_calendars import attach, calendar, pool, typ


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgres'])
def both(request):
    return request.getfixturevalue(request.param)


def current_openings(h):
    opening = calendar(h)
    attach(h, opening)
    h.shift(h.workspace())
    command = {'kind': 'catalogue.update', 'target_id': opening['id'], 'expected_revision': opening['revision'],
               'payload': {'catalogue': 'operating_calendars', 'reason': 'Review synthetic opening hours',
                           'value': {'name': opening['name'], 'starts_on': opening['starts_on'],
                                     'definition': {**opening['definition'], 'week': []}}}}
    return command, 'admin'


def live_memberships(h):
    ident, revision, _ = _build_rank_cover_fixture(h)
    return {'kind': 'membership.end', 'target_id': ident, 'expected_revision': revision,
            'payload': {'reason': 'Review a synthetic rank change', 'ends_on': '2026-10-05'}}, 'coordinator'


def projected_event(h):
    resource = pool(h, capacity=2)
    duty_type = typ(h, resource, resources=[{'resource_pool_id': resource['id'], 'units': 2}])
    h.shift(h.workspace(), typ=duty_type['id'])
    series = event(h, event_type(h, blocks_duties=True), repeat=repeat(), repeat_until='2026-10-26')
    with transaction(h.app.state.engine, write=True) as db:
        for occurrence in db.scalars(select(m.EventOccurrence).where(m.EventOccurrence.event_id == series['id'])):
            db.delete(occurrence)  # Missing occurrences of the series are projected from the pinned instant.
    return change(resource, capacity=1), 'admin'


def cover_full(h):
    grant, _ = _build_grant_lifecycle_fixture(h)
    return {'kind': 'grant.revoke', 'target_id': grant['id'], 'expected_revision': grant['revision'],
            'payload': {'reason': 'Review synthetic forward cover', 'ends_on': '2026-10-05'}}, 'cover-review'


def cover_limited(h):
    command, _ = cover_full(h)
    return command, 'credentialer'


def catalogue_ending(h):
    _, row = _build_person_lifecycle_fixture(h)
    return person_change(row, active=False), 'admin'


CASES = {'current_openings': current_openings, 'live_memberships': live_memberships,
         'projected_event': projected_event, 'cover_full': cover_full, 'cover_limited': cover_limited,
         'catalogue_ending': catalogue_ending}


def route_preview(h, command, role):
    """Run the real route and record each phase's clock reads, the pinned instant and where snapshots are built."""
    phase, clock_reads, built, seen = ['request'], {}, [], {}
    flowing = m.clock_now

    def clock():
        clock_reads[phase[-1]] = clock_reads.get(phase[-1], 0) + 1
        if phase[-1] in {'build', 'evaluate'}:
            frames = [frame.name for frame in traceback.extract_stack()[:-1] if '/apps/' in frame.filename]
            seen.setdefault('late_clock', set()).add(tuple(frames[-3:]))
        return flowing()

    def in_phase(name, function, record=None):
        def wrapped(*args, **kwargs):
            if record:
                record(*args)
            phase.append(name)
            try:
                return function(*args, **kwargs)
            finally:
                phase.pop()
        return wrapped

    def keep_trial(db, actor, command, before, settings):
        seen.update(actor=actor, command=command, settings=settings)

    def keep_build(engine, prepared):
        seen['captured_at'] = pickle.loads(prepared['captured'][0])[0] if prepared['captured'] else None
        seen['cover_at'] = prepared['cover_at']

    real_snapshot = preview_service.domain_snapshot

    def snapshot(db, workspace, **kwargs):
        if phase[-1] == 'build':
            assert not db.connection().info.get('rota_write')
            if db.get_bind().dialect.name == 'postgresql':
                assert db.scalar(text('SHOW transaction_read_only')) == 'on'
            built.append(workspace.id)
        return real_snapshot(db, workspace, **kwargs)

    h.client(role)  # Sign in before the measured request.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(m, 'clock_now', clock)
        patch.setattr(preview_service, 'domain_snapshot', snapshot)
        for name, label, record in (('capture_before', 'reader', None), ('prepare_preview', 'writer', keep_trial),
                                    ('build_preview', 'build', keep_build), ('evaluate_preview', 'evaluate', None)):
            patch.setattr(preview_service, name, in_phase(label, getattr(preview_service, name), record))
        reply = preview(h, command, role=role)
    return reply, clock_reads, built, seen


def on_writer_reply(h, seen):
    """Trusted result: before, trial and proposed snapshots all built under one writer at the pinned instant."""
    actor, command, settings = seen['actor'], seen['command'], seen['settings']
    live = command.kind.startswith('membership.')
    cover_only = command.kind in preview_service.COVER_WRITES
    built = {}

    def in_savepoint(db, organisation_id, rows, *, captured_at, issued_sources, before_baselines):
        assert db.in_nested_transaction() and db.connection().info.get('rota_write')
        assert captured_at == seen['captured_at']
        db.flush()
        built['publications'] = preview_service.publication_ids(db, [w.id for w in rows])
        built['rows'] = {w.id: (w.name, w.status,
            snapshots.domain_snapshot(db, w, operational=True, current_openings=True, include_manifest=False,
                                      live_memberships=live),
            snapshots.domain_snapshot(db, w, mandatory_rules=False) if w.status in LIVE and not cover_only else None)
            for w in rows}
        return 'built in the savepoint'

    with pytest.MonkeyPatch.context() as patch:
        freeze_clock(patch, seen['captured_at'])
        patch.setattr(preview_service, 'capture_catalogue_sources', in_savepoint)
        with transaction(h.app.state.engine, write=True) as db:
            bind_organisation(db, actor.organisation_id)
            db.info['_request_parents'] = {}
            before = preview_service.capture_before(db, actor, command, skip_contact_snapshots=False)
            fresh = {w.id: snapshots.domain_snapshot(db, w, operational=True, current_openings=True,
                                                     include_manifest=False, live_memberships=live)
                     for w in db.scalars(select(m.Workspace).where(m.Workspace.id.in_(list(before.snapshots))))}
            # The writer's production before-capture matches a fresh default build at the same instant.
            assert fresh == before.snapshots
            prepared = preview_service.prepare_preview(db, actor, command, before, settings)
            assert prepared.pop('captured') == ('built in the savepoint' if before.snapshots else None)
            prepared.pop('actor'), prepared.pop('before')
            publications = built.get('publications', {}) if prepared['cover_at'] is not None else {}
            prepared['workspaces'] = [{'workspace_id': ident, 'name': built['rows'][ident][0],
                'status': built['rows'][ident][1], 'before': fresh[ident], 'publication_id': publications.get(ident),
                'after': built['rows'][ident][2], 'saved': built['rows'][ident][3]} for ident in before.snapshots]
        reply = json.loads(json.dumps(preview_service.evaluate_preview(prepared)))
    return reply, prepared


@pytest.mark.parametrize('case', list(CASES))
def test_off_writer_reply_equals_on_writer_reply_at_the_pinned_instant(both, case):
    h = both
    command, role = CASES[case](h)
    reply, clock_reads, built, seen = route_preview(h, command, role)
    expected, prepared = on_writer_reply(h, seen)
    assert reply == expected, case

    workspaces = prepared['workspaces']
    # A credentialer without team read sees only rotas they are on; this one sees none.
    assert bool(workspaces) == (case != 'cover_limited')
    # One instant read under the writer serves the event currency check, the proposed snapshots and lost cover.
    assert (seen['captured_at'] is None) == (case == 'cover_limited')
    if seen['captured_at'] is None:
        # With no rota to rebuild, own cover is still bounded by the trial's instant; there is nothing to capture.
        assert seen['cover_at'] is not None and prepared['cover_at'] is not None
    else:
        assert prepared['cover_at'] in (None, seen['captured_at']) and seen['cover_at'] == prepared['cover_at']
    assert clock_reads.get('writer', 0) >= 1 and 'evaluate' not in clock_reads
    # The off-writer build reads the clock only where the value cannot matter: with no recurring event in the
    # window, stored occurrences are filtered by the window alone. With one, the pinned instant is passed in.
    late = seen.get('late_clock', set())
    assert late <= {('protected_facts', 'blocking_occurrences', 'now')}, late
    assert not (late and case == 'projected_event'), late
    print(json.dumps({'case': case, 'clock_reads': clock_reads, 'late_clock': sorted(late)}))
    # Proposed (and saved draft) snapshots are built on the read-only replay, never on the writer.
    saved = sum(w['saved'] is not None for w in workspaces)
    assert sorted(built) == sorted([w['workspace_id'] for w in workspaces]
                                   + [w['workspace_id'] for w in workspaces if w['saved'] is not None])
    assert len(built) == len(workspaces) + saved

    if case == 'current_openings':
        [impact] = reply['impacts']
        assert {f['code'] for f in impact['introduced']} >= {'CALENDAR_CLOSED'}
        assert '_preview_openings' in workspaces[0]['after']
    elif case == 'live_memberships':
        assert reply['rank_cover']['published_impact']['count'] == 1
        assert reply['rank_cover']['draft_impact']['count'] == 1
        assert any(w['status'] == 'published' for w in workspaces)
    elif case == 'projected_event':
        projected = [fact for fact in workspaces[0]['before']['scheduling_facts'] if fact.get('event_occurrence_id')]
        assert projected, 'the recurring blocking event projects protected time into the compared snapshots'
        assert {f['code'] for f in reply['impacts'][0]['introduced']} >= {'POOLED_RESOURCE_CAPACITY'}
    elif case == 'cover_full':
        assert reply['published_impact']['count'] == reply['draft_impact']['count'] == 1
        assert 'impacts' not in reply and reply['cover_preview']
    elif case == 'cover_limited':
        assert reply['cover_limited'] and 'workspace_count' not in reply
        assert reply['published_impact'] == reply['draft_impact'] == {'count': 0, 'sessions': []}
    else:
        assert reply['cover_preview'] and reply['impacts']
        assert reply['published_impact']['count'] == reply['draft_impact']['count'] == 1


@pytest.mark.parametrize('case', list(CASES))
def test_pinned_instant_is_not_reread_after_the_writer(both, case):
    """A clock that jumps a week after the trial cannot change the off-writer build or evaluation."""
    h = both
    command, role = CASES[case](h)
    reply, _, _, _ = route_preview(h, command, role)
    real_build, real_evaluate, flowing = preview_service.build_preview, preview_service.evaluate_preview, m.clock_now
    jumped = []

    with pytest.MonkeyPatch.context() as patch:
        def build_after_jump(engine, prepared):
            if prepared['captured'] is None:
                return real_build(engine, prepared)
            pinned = pickle.loads(prepared['captured'][0])[0]
            # A week later projected occurrences have ended and the local date has moved.
            patch.setattr(m, 'clock_now', lambda: pinned + timedelta(days=7))
            jumped.append(pinned)
            return real_build(engine, prepared)

        def evaluate_then_restore(prepared):
            try:
                return real_evaluate(prepared)
            finally:
                patch.setattr(m, 'clock_now', flowing)

        patch.setattr(preview_service, 'build_preview', build_after_jump)
        patch.setattr(preview_service, 'evaluate_preview', evaluate_then_restore)
        later = preview(h, command, role=role)
    assert bool(jumped) == (case != 'cover_limited') and later == reply
