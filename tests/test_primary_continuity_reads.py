"""Run the shadow reader against the real snapshot and both storage engines in CI."""
from datetime import date

import pytest
from sqlalchemy import update

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services.primary_continuity import load_primary_continuity
from packages.domain.time import aware
from .test_period_lanes_migration import FIRST, LAST, MID, period, sibling
from .test_published_assignments import duty, issue
from .unit_seed import fast_shift, fast_workspace

pytestmark = [pytest.mark.integration, pytest.mark.parametrize(
    'h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)]


def test_primary_shadow_preserves_manual_selection_and_adds_only_shared_primary_duties(h):
    earlier = fast_workspace(h, 'Before')
    fast_shift(h, earlier)
    current = fast_workspace(h, 'During', '2026-10-11', '2026-10-18')
    later = fast_workspace(h, 'After', '2026-10-18', '2026-10-25')
    fast_shift(h, later, '2026-10-18T08:00:00+02:00', '2026-10-18T12:00:00+02:00')
    scenario = fast_workspace(h, 'Scenario')
    fast_shift(h, scenario, people=[h.seed['people'][1]])
    with transaction(h.app.state.engine, write=True) as db:
        w = m.Workspace
        db.execute(update(w).where(w.id.in_([earlier['id'], current['id'], later['id']])).values(lane='primary'))
        db.execute(update(w).where(w.id == current['id']).values(context_draft_id=earlier['id']))
    with transaction(h.app.state.engine, snapshot=True) as db:
        target = db.get(m.Workspace, current['id'])
        manual = snapshots.domain_snapshot(db, target)
        original = manual['fingerprint']
        result = load_primary_continuity(db, target, manual)
        assert [r['workspace_id'] for r in result.external] == [earlier['id'], later['id']]
        assert [r['participants'][0]['person_id'] for r in result.external] == [h.seed['people'][0]] * 2
        assert (result.evidence.automatic_only, result.evidence.manual_only, result.evidence.changed) == (1, 0, 0)
        assert {d.period_id for d in result.evidence.context_deps} == {earlier['id'], later['id']}
        assert [r['workspace_id'] for r in manual['shifts']] == [earlier['id']]
        assert manual['context_draft']['id'] == target.context_draft_id == earlier['id']
        assert manual['fingerprint'] == original
        assert not db.dirty and not db.new and not db.deleted
        with pytest.raises(ValueError, match='primary snapshot'):
            load_primary_continuity(db, db.get(m.Workspace, scenario['id']), manual)


def test_issued_midnight_shared_safety_and_foreign_or_hidden_drafts(h):
    seed = h.seed

    def session(start, end):
        return duty(seed['people'][0], aware(start), aware(end), id=m.uid(), assignment_type_id=seed['type'])

    overnight = session('2026-01-14T21:59Z', '2026-01-15T03:00Z')
    replaced = session('2026-01-14T22:00Z', '2026-01-15T02:00Z')
    shared = session('2026-01-21T10:00Z', '2026-01-21T12:00Z')
    with transaction(h.app.state.engine, write=True) as db:
        original = issue(db, seed, [overnight, replaced], zone='Europe/Athens', effective_until=MID, project=False)
        target = period(seed, starts_on=MID)
        db.execute(m.Workspace.__table__.insert(), target)
        peer = sibling(db, seed)
        neighbour = issue(db, peer, [shared], project=False)
        issue(db, sibling(db, seed, foreign=True), [shared], project=False)
        # These periods must never close a gap, even when the operator can see all workspaces.
        first = date(2026, 2, 4)
        hidden = period(seed, starts_on=LAST, ends_on=first)
        for values in (hidden, period(peer, starts_on=LAST, ends_on=first),
                       period(seed, starts_on=LAST, ends_on=first, lane='what_if')):
            db.execute(m.Workspace.__table__.insert(), values)
        access_id = m.uid()
        db.execute(m.WorkspaceAccessVersion.__table__.insert(), dict(
            id=access_id, workspace_id=hidden['id'], actor_id=hidden['created_by'],
            visibility='private', purpose='sandbox', reason='Synthetic private scenario'))
        db.execute(update(m.Workspace).where(m.Workspace.id == hidden['id']).values(access_version_id=access_id))
        expected = {original.workspace_id, neighbour.workspace_id}
    with transaction(h.app.state.engine, snapshot=True) as db:
        workspace = db.get(m.Workspace, target['id'])
        manual = snapshots.domain_snapshot(db, workspace)
        shadow = load_primary_continuity(db, workspace, manual)
        assert [row['id'] for row in shadow.external] == [overnight['id'], shared['id']]
        assert {dep.period_id for dep in shadow.evidence.context_deps} == expected
        window = shadow.evidence.window
        assert [(p.starts_on, p.ends_on) for p in window.covering_periods] == [(FIRST, MID)]
        assert [(g.starts_on, g.ends_on, g.side) for g in window.unplanned_gaps] == [
            (window.lookback[0], FIRST, 'lookback'), (LAST, window.lookahead[1], 'lookahead')]


def test_live_replacement_matches_the_existing_published_read_without_double_counting(h):
    from .test_schedule_overlaps import published_rota, replacement

    old = published_rota(h)
    h.publish(replacement(h, old))
    current = fast_workspace(h, 'Next', '2026-10-15', '2026-10-22')
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Workspace).where(m.Workspace.id == current['id']).values(lane='primary'))
    with transaction(h.app.state.engine, snapshot=True) as db:
        target = db.get(m.Workspace, current['id'])
        manual = snapshots.domain_snapshot(db, target)
        shadow = load_primary_continuity(db, target, manual)
        assert shadow.evidence.same_duties
        assert [(p.starts_on, p.ends_on) for p in shadow.evidence.window.covering_periods] == [
            (date(2026, 10, 4), date(2026, 10, 8)), (date(2026, 10, 8), date(2026, 10, 15))]
        assert [r['participants'][0]['person_id'] for r in shadow.external] == h.seed['people'][:2]
        assert len({r['id'] for r in shadow.external}) == 2


def test_shared_legacy_primary_sandbox_remains_manual_only_and_leaves_a_gap(h):
    from .test_planning_groups_drafts import private

    sandbox = fast_shift(h, private(h))['workspace']
    shared = h.command('coordinator', 'workspace.share', {'reason': 'Synthetic comparison'},
                       sandbox['id'], sandbox['revision'])['workspace']
    assert (shared['visibility'], shared['purpose']) == ('shared', 'sandbox')
    current = fast_workspace(h, 'During', '2026-10-11', '2026-10-18')
    other = h.command('coordinator', 'workspace.create', {
        'name': 'Ordinary shared draft', 'starts_on': '2026-10-18', 'ends_on': '2026-10-25',
        'visibility': 'shared', 'purpose': 'alternative'}, hydrate_validation=False)['workspace']
    fast_shift(h, other, '2026-10-18T08:00:00+02:00', '2026-10-18T12:00:00+02:00')
    with transaction(h.app.state.engine, write=True) as db:
        w = m.Workspace
        db.execute(update(w).where(w.id.in_([shared['id'], current['id'], other['id']])).values(lane='primary'))
        db.execute(update(w).where(w.id == current['id']).values(context_draft_id=shared['id']))
    with transaction(h.app.state.engine, snapshot=True) as db:
        target = db.get(m.Workspace, current['id'])
        manual = snapshots.domain_snapshot(db, target)
        shadow = load_primary_continuity(db, target, manual)
        assert [r['workspace_id'] for r in manual['shifts']] == [shared['id']]
        assert [r['workspace_id'] for r in shadow.external] == [other['id']]
        assert [d.period_id for d in shadow.evidence.context_deps] == [other['id']]
        window = shadow.evidence.window
        assert [p.period_id for p in window.covering_periods] == [other['id']]
        assert [(g.starts_on, g.ends_on) for g in window.unplanned_gaps if g.side == 'lookback'] == [window.lookback]


def test_long_cycle_reprojects_distant_capacity_and_binds_the_result(h):
    from .test_accounting_calendars_migration import calendar

    current = fast_workspace(h)
    later = fast_workspace(h, 'Later', '2026-11-25', '2026-12-02')
    start, end = '2026-11-25T08:00Z', '2026-11-25T12:00Z'
    person = h.seed['people'][0]
    fast_shift(h, later, start, end, people=[person])
    with transaction(h.app.state.engine, write=True) as db:
        db.add(calendar(h.seed, kind='fixed_cycle', planning_cadence='custom', cycle_days=70, anchor_on=FIRST))
        db.execute(update(m.Workspace).where(m.Workspace.id.in_([current['id'], later['id']])).values(lane='primary'))
        db.execute(update(m.Shift).where(m.Shift.workspace_id == later['id']).values(series_snapshot={
            'definition': {'usual_assignees_fixed': True, 'default_person_ids': [person],
                           'capacity_slot_absence_closure': True}}))

    def read():
        with transaction(h.app.state.engine, snapshot=True) as db:
            target = db.get(m.Workspace, current['id'])
            assert (aware(start).date() - target.ends_on).days == 45
            manual = snapshots.domain_snapshot(db, target)
            before = list(manual['availability'])
            shadow = load_primary_continuity(db, target, manual)
            assert manual['availability'] == before and not manual['shifts']
            assert not any(row['person_id'] == person and aware(row['start']) == aware(start) for row in before)
            assert shadow.evidence.window.lookahead == (target.ends_on, date(2026, 12, 20))
            (duty_row,) = shadow.external
            (dep,) = shadow.evidence.context_deps
            assert duty_row['workspace_id'] == dep.period_id == later['id']
            return duty_row, dep

    healthy, original = read()
    assert not healthy['closed'] and not healthy['capacity_absence']['closed_session']
    assert healthy['usual_assignee_unavailability'] == []
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(person_id=person, department_id=h.seed['department_id'], start=aware(start),
                              end=aware(end), kind='approved_leave', private_reason='Synthetic leave',
                              recorded_by=h.seed['identities']['admin']))
    away, changed = read()
    assert away['closed'] and away['capacity_absence']['closed_session']
    assert away['usual_assignee_unavailability'] == [
        {'person_id': person, 'codes': ['UNAVAILABLE'], 'fully_unavailable': True}]
    assert changed.revision == original.revision and changed.content_fingerprint != original.content_fingerprint
