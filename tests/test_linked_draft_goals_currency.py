"""Balance says a rota's score is current exactly when the rota page does, also for a rota planned from earlier drafts."""
import pytest

from apps.api import models as m
from apps.api.db import transaction
from tests.test_generation_sequence import begin, linked, work

DATABASES = ['h', pytest.param('pg', marks=pytest.mark.postgres)]


class Balance:
    """One planner's open Balance pages: each read sends the tag of the answer the browser still has."""

    def __init__(self, h, drafts):
        self.h, self.client, self.shown = h, h.client('coordinator'), {}
        for draft in drafts:
            h.command('coordinator', 'workspace.validate', {'reason': 'Check before planning on'},
                      draft['id'], h.detail(draft)['workspace']['revision'])
        assert [self.read(draft) for draft in drafts] == [(200, True)] * len(drafts)
        assert [self.read(draft) for draft in drafts] == [(304, True)] * len(drafts)

    def read(self, draft):
        """The status and whether the page then shows a current score, which must agree with the rota page."""
        path = '/api/fairness/goals?workspace_id=' + draft['id']
        old = self.shown.get(draft['id'])
        response = self.client.get(path, headers={'If-None-Match': old.headers['etag']} if old else {})
        assert response.status_code in (200, 304), response.text
        if response.status_code == 200:
            self.shown[draft['id']] = response
        body = self.shown[draft['id']].json()
        with transaction(self.h.app.state.engine, write=True) as db:
            db.query(m.WorkspaceReadProjection).delete()
        assert body == self.h.get('coordinator', path)
        assert body['schedule']['fresh'] is self.h.detail(draft)['workspace']['validation_current']
        return response.status_code, body['schedule']['fresh']


def add_session(h, draft, day):
    h.shift(h.detail(draft)['workspace'], start=f'{day}T08:00:00+03:00', end=f'{day}T12:00:00+03:00',
            people=[h.seed['people'][0]])


@pytest.mark.parametrize('database', DATABASES)
def test_an_edit_of_the_earlier_draft_reaches_the_score_of_the_draft_planned_from_it(database, request):
    h = request.getfixturevalue(database)
    first, second = linked(h, with_fixed=True)
    balance = Balance(h, [second])

    add_session(h, first, '2026-10-06')

    assert balance.read(second) == (200, False)


@pytest.mark.parametrize('database', DATABASES)
def test_each_of_three_linked_drafts_follows_the_draft_before_it(database, request):
    h = request.getfixturevalue(database)
    first, second, third = linked(h, 3, with_fixed=True)
    balance = Balance(h, [second, third])

    add_session(h, first, '2026-10-06')
    # The third draft's check reads the second draft's duties, and those did not change.
    assert [balance.read(second), balance.read(third)] == [(200, False), (304, True)]

    add_session(h, second, '2026-10-13')
    assert balance.read(third) == (200, False)


@pytest.mark.parametrize('backend', DATABASES)
def test_a_run_the_worker_applies_to_the_earlier_draft_reaches_the_score_of_the_next(cp_sat_engine, backend):
    h = cp_sat_engine
    first, second = linked(h, with_fixed=True)
    balance = Balance(h, [second])
    before = h.detail(first)['workspace']['content_revision']

    begin(h, [first, second])
    work(h)  # The run finds the assignments.
    work(h)  # The sequence applies them to the first draft.

    assert h.detail(first)['workspace']['content_revision'] > before
    assert h.detail(second)['workspace']['content_revision'] == second['content_revision']
    assert balance.read(second) == (200, False)


@pytest.mark.parametrize('database', DATABASES)
def test_an_edit_of_an_unrelated_draft_costs_no_new_answer(database, request):
    h = request.getfixturevalue(database)
    _, second = linked(h, with_fixed=True)
    other = h.workspace('Unrelated draft', '2026-11-01', '2026-11-08')
    balance = Balance(h, [second])

    add_session(h, other, '2026-11-03')

    assert balance.read(second) == (304, True)


def quota_weeks(h, days, *, official=False):
    """One duty per week for the same person. The first plan optionally revises an issued duty."""
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-25',
              'metric': 'duties', 'window_alignment': 'rolling', 'window_days': days,
              'comparison': 'maximum', 'amount': 4 if official else 3}, {'person_id': h.seed['people'][0]})
    if official:
        held = h.shift(h.workspace('Issued first week'), people=[h.seed['people'][1]])['workspace']
        held = h.shift(held, '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00')['workspace']
        h.publish(held)
    drafts = []
    for day in (4, 11, 18):
        start = f'2026-10-{day:02}'
        draft = h.command('coordinator', 'workspace.create', {
            'name': 'Linked week ' + start, 'starts_on': start, 'ends_on': f'2026-10-{day + 7:02}',
            **({'context_draft_id': drafts[-1]['id']} if drafts else {}),
        })['workspace']
        drafts.append(h.shift(draft, start + 'T08:00:00+02:00', start + 'T12:00:00+02:00')['workspace'])
    return drafts


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('days', [21, 7])
def test_standalone_check_and_score_follow_only_drafts_in_the_quota_window(database, request, days):
    from apps.api import snapshots
    from packages.domain.validation import evaluate

    h = request.getfixturevalue(database)
    first, second, third = quota_weeks(h, days)
    balance = Balance(h, [third])
    before = h.snapshot(third)
    original = h.detail(third)['workspace']
    assert original['validation_current'] is True
    counts = [3] if days == 21 else [1] * 7
    for check in (original['validation'], evaluate(before)):
        assert check['valid'] and check['quota_report']['complete']
        assert [row['actual'] for row in check['quota_report']['rows']] == counts
    assert before['context_draft']['id'] == second['id']
    with transaction(h.app.state.engine) as db:
        stamp = snapshots.preparation_stamp(db, db.get(m.Workspace, third['id']))

    add_session(h, first, '2026-10-06')

    assert balance.read(third) == ((200, False) if days == 21 else (304, True))
    after = h.snapshot(third)
    detail = h.detail(third)
    assert detail['current_fingerprint'] == after['fingerprint']
    assert detail['workspace']['validation_current'] is (days == 7)
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Workspace, third['id']).validation
        assert stored['fingerprint'] == before['fingerprint']
        assert [row['actual'] for row in stored['quota_report']['rows']] == counts
    if days == 7:
        assert before['fingerprint'] == after['fingerprint']
        assert not any(row['workspace_id'] == first['id'] for row in after['shifts'])
        return
    assert before['fingerprint'] != after['fingerprint']
    with transaction(h.app.state.engine) as db:
        assert not snapshots.currency_match(stamp, snapshots.preparation_stamp(db, db.get(m.Workspace, third['id'])))
    assert ('2026-10-04', '2026-10-11') in after['quota_context']['planned_publication_intervals']
    h.lifecycle(detail['workspace'], 'validate')
    refreshed = h.detail(third)['workspace']
    assert refreshed['validation_current'] is True
    saved = refreshed['validation']
    assert saved['quota_report']['complete'] and not saved['valid']
    assert [row['actual'] for row in saved['quota_report']['rows']] == [4]
    assert [f['code'] for f in saved['findings'] if f['severity'] == 'error'] == ['QUOTA_ABOVE_MAXIMUM']


@pytest.mark.parametrize('database', DATABASES)
def test_publication_spanning_two_drafts_only_counts_starts_in_the_earlier_draft_for_pairing(database, request):
    h = request.getfixturevalue(database)
    issued = h.workspace('Two published weeks', end='2026-10-18')
    # Midnight in the second week is still the previous UTC date.
    issued = h.shift(issued, '2026-10-11T00:00:00+02:00', '2026-10-11T04:00:00+02:00',
                     people=[h.seed['people'][1]])['workspace']
    h.publish(issued)
    first, second, third = quota_weeks(h, 7)
    balance = Balance(h, [third])
    before = h.snapshot(third)
    assert [p['workspace_id'] for p in before['quota_context']['publications']] == [issued['id']]
    assert 'history' not in before['context_draft']
    add_session(h, first, '2026-10-06')
    assert balance.read(third) == (304, True)
    assert h.snapshot(third)['fingerprint'] == before['fingerprint']
    add_session(h, second, '2026-10-13')
    assert balance.read(third) == (200, False)


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('action', ['submit', 'approve', 'publish'])
def test_restored_quota_context_blocks_official_transitions(database, request, action):
    from packages.domain.validation import evaluate

    h = request.getfixturevalue(database)
    first, second, third = quota_weeks(h, 21)
    add_session(h, first, '2026-10-06')
    archived = h.lifecycle(second, 'archive')['workspace']
    # An archived alternative and its earlier drafts are not official work.
    inactive = h.snapshot(third)
    assert 'context_draft' not in inactive
    checked = evaluate(inactive)
    assert checked['valid'] and checked['quota_report']['complete']
    assert [row['actual'] for row in checked['quota_report']['rows']] == [1]
    h.lifecycle(third, 'validate')
    if action != 'submit':
        third = h.lifecycle(third, 'submit')['workspace']
    if action == 'publish':
        third = h.lifecycle(third, 'approve', 'approver')['workspace']

    h.lifecycle(archived, 'restore')
    restored = h.snapshot(third)
    assert restored['context_draft']['id'] == second['id']
    check = evaluate(restored)
    assert not check['valid'] and [r['actual'] for r in check['quota_report']['rows']] == [4]
    assert 'QUOTA_ABOVE_MAXIMUM' in {f['code'] for f in check['findings']}
    refused = h.lifecycle(third, action, 'approver' if action == 'approve' else 'coordinator', status=409)
    assert refused['error']['code'] == 'CONTEXT_DRAFT_UNPUBLISHED'
    assert h.detail(third)['workspace']['status'] == third['status']
    with transaction(h.app.state.engine) as db:
        assert db.query(m.Publication).filter_by(workspace_id=third['id']).count() == 0


@pytest.mark.parametrize('database', DATABASES)
def test_first_draft_replaces_only_matched_issued_duties_in_a_third_week_check(database, request):
    from packages.domain.validation import evaluate

    h = request.getfixturevalue(database)
    first, second, third = quota_weeks(h, 21, official=True)
    data = h.snapshot(third)
    [publication] = data['quota_context']['publications']
    assert sorted((row['workspace_id'], row['start'][:10]) for row in data['shifts']) == sorted([
        (first['id'], '2026-10-04'), (publication['workspace_id'], '2026-10-07'),
        (second['id'], '2026-10-11'), (third['id'], '2026-10-18')])
    assert [row['actual'] for row in evaluate(data)['quota_report']['rows']] == [4]


@pytest.mark.parametrize('database', DATABASES)
def test_inaccessible_ancestor_is_never_a_source_or_a_complete_check(database, request):
    from packages.domain.validation import evaluate

    h = request.getfixturevalue(database)
    first, second, third = quota_weeks(h, 21)
    private = h.command('coordinator', 'workspace.create', {
        'name': 'Private alternative', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    private = h.shift(private)['workspace']
    # Simulate a stored link the current command would reject. Even a system
    # session with no actor visibility filter must refuse private history.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, second['id']).context_draft_id = private['id']
    data = h.snapshot(third)
    assert {row['workspace_id'] for row in data['shifts']} == {third['id'], second['id']}
    assert first['id'] not in str(data['context_draft']) and private['id'] not in str(data['context_draft'])
    check = evaluate(data)
    assert not check['quota_report']['complete'] and not check['valid']
    assert 'QUOTA_CONTEXT_MISSING' in {f['code'] for f in check['findings']}


@pytest.mark.parametrize('backend', DATABASES)
def test_completed_proposal_requires_revalidation_after_a_quota_ancestor_changes(cp_sat_engine, backend):
    from tests.test_run_list_currency import Runs

    h = cp_sat_engine
    first, _, third = quota_weeks(h, 21)
    third = h.shift(third, '2026-10-20T08:00:00+02:00', '2026-10-20T12:00:00+02:00', people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': third['id'], 'kind': 'generation'},
                    revision=third['revision'])['job']
    work(h)
    runs = Runs(h, third, job['id'])
    assert [runs.read('rota'), runs.read('rota')] == [(200, 'current'), (304, 'current')]
    add_session(h, first, '2026-10-06')
    assert runs.read('rota') == (200, 'revalidation_required')


@pytest.mark.parametrize('database', DATABASES)
def test_shortened_issued_night_blocks_the_minimum_and_tracks_the_amendment(database, request):
    from packages.domain.validation import evaluate
    from tests.test_planning_groups_drafts import edit

    h = request.getfixturevalue(database)
    start = '2026-10-10T22:00:00+02:00'
    issued = h.publish(h.shift(h.workspace(), start, '2026-10-11T06:00:00+02:00')['workspace'])
    person = h.seed['people'][0]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-11', 'ends_on': '2026-10-25',
              'metric': 'scheduled_hours', 'comparison': 'minimum', 'amount': 5, 'proration_bounds': 'none'},
             {'person_id': person})
    first = h.workspace('Shortened night', base=issued['publication_id'])
    [night] = h.detail(first)['shifts']

    def shorten(draft, stop):
        return edit(h, draft, night, [{'person_id': person, 'start': start, 'end': stop}], end=stop)['workspace']

    first = shorten(first, '2026-10-11T00:00:00+02:00')
    previous = first
    for day in (11, 18):
        previous = h.command('coordinator', 'workspace.create', {
            'name': f'Week {day}', 'starts_on': f'2026-10-{day}', 'ends_on': f'2026-10-{day + 7}',
            'context_draft_id': previous['id']})['workspace']
    third = h.shift(previous, '2026-10-18T08:00:00+02:00', '2026-10-18T12:00:00+02:00')['workspace']
    balance = Balance(h, [third])
    saved = h.detail(third)['workspace']['validation']
    assert [row['actual'] for row in saved['quota_report']['rows']] == [4]
    assert saved['quota_report']['complete'] and not saved['valid']
    assert 'QUOTA_BELOW_MINIMUM' in {f['code'] for f in saved['findings']}
    assert saved['quota_report']['source_drafts'][-1]['workspace_id'] == first['id']

    shorten(first, '2026-10-11T01:00:00+02:00')
    assert balance.read(third) == (200, False)
    after = evaluate(h.snapshot(third))
    assert after['valid'] and [r['actual'] for r in after['quota_report']['rows']] == [5]


@pytest.mark.parametrize('backend', DATABASES)
def test_frozen_quota_without_manifests_is_never_offered_for_apply(cp_sat_engine, backend):
    from sqlalchemy import update
    from apps.api.serialization import job_read_metadata, job_result_projection
    from tests.test_autoschedule_unknown_continue import apply

    h = cp_sat_engine
    first, _, third = quota_weeks(h, 21)
    third = h.shift(third, '2026-10-20T08:00:00+02:00', '2026-10-20T12:00:00+02:00', people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': third['id'], 'kind': 'generation'},
                    revision=third['revision'])['job']
    work(h)
    path = '/api/jobs/' + job['id']
    assert h.get('coordinator', path)['job']['currency'] == 'current'
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        frozen = {k: v for k, v in row.input_snapshot.items() if k not in ('input_manifest', 'generation_manifest')}
        result = {k: v for k, v in row.result.items() if k != 'generation_manifest'}
        assert frozen['quota_context'] and frozen['context_draft']
        fingerprint = row.input_fingerprint
    for old_projection in (True, False):
        indexed = job_read_metadata(frozen, result)
        if old_projection:
            assert indexed['input_snapshot'].pop('_linked_quota') is True
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == job['id']).values(
                input_snapshot=frozen, result=result, read_metadata=indexed,
                result_summary=job_result_projection('generation', result)))
        assert (h.snapshot(third)['fingerprint'] == fingerprint) is old_projection
        history = h.get('coordinator', '/api/jobs?workspace_id=' + third['id'])['jobs']
        [listed] = [entry for entry in history if entry['id'] == job['id']]
        for view in [listed, *(h.get('coordinator', path + suffix)['job'] for suffix in ('/status', '', '?full=true'))]:
            assert view['result_stale'] is True and view['currency'] == 'unknown'
        assert apply(h, third, job, status=409)['error']['code'] == 'STALE_SCHEDULER'
        if old_projection:
            add_session(h, first, '2026-10-06')
