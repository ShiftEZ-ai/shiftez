"""A command reuses rows its own transaction already read; every check, stamp and reader projection still runs."""
from collections import Counter
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services import planning
from tests.test_generation_apply_scale import completed_proposal
from tests.test_overtime_offered_api import observed_offer as observed_offer
from tests.test_staff_wishes import wish

POSTGRES = pytest.param('postgresql', marks=pytest.mark.postgres)
both = pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)


def proposal(h):
    """A one-session draft and a completed proposal that staffs it with a person holding a wish on that day."""
    w = h.shift(h.workspace(), people=[])['workspace']
    wish(h, '2026-10-04', kind='prefer_off')
    session, = h.detail(w)['shifts']
    job = completed_proposal(h, w, [{'shift_id': session['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': session['start'], 'end': session['end']}}])
    return w, session, job


def apply(h, w, job, key):
    response = h.client('coordinator').post('/api/commands', headers={'idempotency-key': key}, json={
        'kind': 'generation.apply', 'expected_revision': w['revision'],
        'payload': {'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Apply the synthetic proposal'}})
    assert response.status_code == 200, response.text
    return response.json()


@both
def test_an_applied_proposal_answers_with_the_seats_a_reread_gives_and_replays_only_while_current(h):
    w, session, job = proposal(h)
    key = str(uuid4())
    saved = apply(h, w, job, key)
    assert saved['reconciliation']['status'] == 'applied' and saved['job']['status'] == 'applied'
    assert 'seat_currency' not in saved and 'workspace_reread_required' not in saved
    assert saved['workspace']['revision'] == w['revision'] + 1 and saved['workspace']['can_undo']
    reread = h.detail(w)
    row, = reread['shifts']
    seat, = row['participants']
    assert seat['person_id'] == h.seed['people'][0] and seat['rank'] and seat['wish_effects']
    for rows in (saved['shifts'], saved['delta']['shifts']):
        assert [patched['participants'] for patched in rows] == [row['participants']]
    assert reread['workspace']['revision'] == saved['workspace']['revision']
    # The stored stamp is the revision the save produced, never the one it started from.
    with transaction(h.app.state.engine) as db:
        receipt = db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.key == key))
        organisation = db.get(m.Organisation, h.seed['organisation_id'])
        assert receipt.result['seat_currency'] == {
            'revisions': {w['id']: db.get(m.Workspace, w['id']).revision},
            'input_revision': organisation.input_revision, 'availability_revision': organisation.availability_revision}
        assert not any(name in p for s in receipt.result['shifts'] for p in s['participants']
                       for name in ('rank', 'wish_effects'))
    assert apply(h, w, job, key)['shifts'] == saved['shifts']
    # Undo takes the proposal off again; the replay then names no one and asks for a reread.
    h.lifecycle(saved['workspace'], 'undo')
    assert not h.detail(w)['shifts'][0]['participants']
    stale = apply(h, w, job, key)
    assert stale['workspace_reread_required'] is True and stale['shifts'] == [] and stale['delta'] is None
    assert h.seed['people'][0] not in str({name: stale.get(name) for name in ('shifts', 'delta', 'issues', 'validation')})


@both
def test_a_reader_who_loses_access_while_applying_gets_only_the_acknowledgement(h, monkeypatch):
    """The reply is projected for the reader as they are after the save, by the one session and role check."""
    from apps.api import commands
    w, _, job = proposal(h)
    real = commands.execute

    def revoked_after_the_save(*args, **kwargs):
        result = real(*args, **kwargs)
        with transaction(h.app.state.engine, write=True) as db:
            for binding in db.scalars(select(m.RoleBinding).where(
                    m.RoleBinding.identity_id == h.seed['identities']['coordinator'])):
                binding.revoked = True
        return result
    monkeypatch.setattr('apps.api.main.execute', revoked_after_the_save)
    body = apply(h, w, job, str(uuid4()))
    assert set(body) <= {'workspace', 'workspace_reread_required', 'delta', 'shifts', 'removed_shift_ids'}
    assert body['workspace_reread_required'] is True and body['shifts'] == [] and body['delta'] is None


@both
def test_an_apply_saves_the_rota_row_once_with_its_check(h):
    w, _, job = proposal(h)
    writes = Counter()

    def counted(_connection, _cursor, statement, *_):
        words = statement.split()
        if words[0] in ('INSERT', 'UPDATE'):
            writes[words[2 if words[0] == 'INSERT' else 1]] += 1
    event.listen(h.app.state.engine, 'before_cursor_execute', counted)
    try:
        saved = apply(h, w, job, str(uuid4()))
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', counted)
    assert writes['workspaces'] == writes['workspace_read_projections'] == writes['change_sets'] == 1, writes
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, w['id'])
        change = db.get(m.ChangeSet, saved['workspace']['undo_change_id'])
        assert (row.revision, row.content_revision) == (w['revision'] + 1, w['content_revision'] + 1)
        assert change.resulting_content_revision == row.content_revision and not change.undone
        assert row.validation['fingerprint'] == snapshots.domain_snapshot(db, row)['fingerprint']


@both
def test_held_sessions_and_sources_build_the_same_snapshot_as_fresh_reads(h):
    w = h.shift(h.workspace())['workspace']
    wish(h, '2026-10-04', kind='prefer_off')
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, w['id'])
        fresh = snapshots.domain_snapshot(db, row)
        assert fresh['wishes']
        held = snapshots.workspace_content(db, row)['shifts']
        assert snapshots.domain_snapshot(db, row, own_shifts=held, complete_own_shifts=True) == fresh
        sources = {}
        first = snapshots.domain_snapshot(db, row, edit_sources=sources)
        assert first['wishes'] == snapshots.domain_snapshot(db, row, edit_sources=sources)['wishes'] == fresh['wishes']
        assert first['fingerprint'] == fresh['fingerprint']
        # The verified baseline answers the hint exactly as its own read does.
        reused = snapshots._baseline_hint(db, row)
    with transaction(h.app.state.engine) as db:
        assert reused == snapshots._baseline_hint(db, db.get(m.Workspace, w['id']))


@both
def test_the_wishes_of_one_edit_are_read_again_for_other_dates_or_state(h):
    w = h.shift(h.workspace())['workspace']
    wish(h, '2026-10-04', kind='prefer_off')
    with transaction(h.app.state.engine) as db, db.no_autoflush:
        row, sources = db.get(m.Workspace, w['id']), {}
        assert snapshots.domain_snapshot(db, row, own_shifts=[], edit_sources=sources, include_manifest=False)['wishes']
        key = sources['wishes'][0]
        with db.no_autoflush:
            row.starts_on = row.starts_on.replace(day=5)
            moved = snapshots._domain_snapshot(db, row, own_shifts=[], _edit_sources=sources, include_manifest=False)
        assert sources['wishes'][0] != key and moved['wishes'] == []
        db.rollback()


def test_an_edit_nothing_observes_is_asked_about_once_and_only_when_the_query_sees_it(h):
    w = h.shift(h.workspace(), people=[])['workspace']
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, w['id'])
        before = snapshots.workspace_content(db, row)
        assert planning.observation_neutral_edit(db, row, before) is True
        with db.no_autoflush:
            assert planning.observation_neutral_edit(db, row, before) is False


def test_applying_a_proposal_still_checks_overtime_observations(h, observed_offer, monkeypatch):
    """An offer makes the department observed: the full before-and-after comparison runs for Apply too."""
    w, _, job = proposal(h)
    calls, real = [], planning.observation_neutral_edit

    def checked(db, workspace, before):
        calls.append(real(db, workspace, before))
        return calls[-1]
    compared = []
    from apps.api.services import overtime_availability
    comparison = overtime_availability.draft_observations_unchanged

    def compare(*args):
        compared.append(comparison(*args))
        return compared[-1]
    monkeypatch.setattr(planning, 'observation_neutral_edit', checked)
    monkeypatch.setattr(overtime_availability, 'draft_observations_unchanged', compare)
    apply(h, w, job, str(uuid4()))
    assert calls == compared == [True]


@both
def test_copied_sessions_are_checked_without_a_read_and_match_a_fresh_check(h, monkeypatch):
    source = h.shift(h.workspace())['workspace']
    reads, real = Counter(), snapshots.shift_records

    def counted(db, rows, **options):
        found = real(db, rows, **options)
        reads.update({row['workspace_id'] for row in found})
        return found
    monkeypatch.setattr(snapshots, 'shift_records', counted)
    copied = h.command('coordinator', 'workspace.create', {'name': 'Synthetic copy', 'starts_on': '2026-10-11',
        'ends_on': '2026-10-18', 'source_workspace_id': source['id'], 'source_revision': source['revision'],
        'copy_people': True}, hydrate_validation=False)
    assert reads[copied['workspace']['id']] == 0, 'The copied sessions are known; nothing reads them back'
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, copied['workspace']['id'])
        fresh = snapshots.domain_snapshot(db, row)
        assert row.validation['fingerprint'] == fresh['fingerprint']
        assert [p['person_id'] for s in fresh['shifts'] if s['id'] in fresh['focus_ids']
                for p in s['participants']] == [h.seed['people'][0]]


@both
def test_the_session_limit_counts_the_sessions_an_expansion_adds(h, monkeypatch):
    from tests.test_series_reconciliation import template
    series = template(h)  # three days a week
    w = h.shift(h.workspace())['workspace']
    payload = {'workspace_id': w['id'], 'series_id': series['id']}
    monkeypatch.setattr(planning, 'MAX_SHIFTS', 3)
    refused = h.command('coordinator', 'series.expand', payload, revision=w['revision'], status=422)
    assert refused['error']['code'] == 'WORKSPACE_LIMIT' and len(h.detail(w)['shifts']) == 1
    monkeypatch.setattr(planning, 'MAX_SHIFTS', 4)
    h.command('coordinator', 'series.expand', payload, revision=w['revision'])
    assert len(h.detail(w)['shifts']) == 4
