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
    check = evaluate(before)
    assert check['valid'] and check['quota_report']['complete']
    assert [row['actual'] for row in check['quota_report']['rows']] == ([3] if days == 21 else [1] * 7)
    assert before['context_draft']['id'] == second['id']
    with transaction(h.app.state.engine) as db:
        stamp = snapshots.preparation_stamp(db, db.get(m.Workspace, third['id']))

    add_session(h, first, '2026-10-06')

    assert balance.read(third) == ((200, False) if days == 21 else (304, True))
    after = h.snapshot(third)
    assert h.detail(third)['current_fingerprint'] == after['fingerprint']
    if days == 7:
        assert before['fingerprint'] == after['fingerprint']
        assert not any(row['workspace_id'] == first['id'] for row in after['shifts'])
        return
    assert before['fingerprint'] != after['fingerprint']
    with transaction(h.app.state.engine) as db:
        assert not snapshots.currency_match(stamp, snapshots.preparation_stamp(db, db.get(m.Workspace, third['id'])))
    assert ('2026-10-04', '2026-10-11') in after['quota_context']['planned_publication_intervals']
    h.lifecycle(h.detail(third)['workspace'], 'validate')
    saved = h.detail(third)['workspace']['validation']
    assert saved['quota_report']['complete'] and not saved['valid']
    assert [row['actual'] for row in saved['quota_report']['rows']] == [4]
    assert [f['code'] for f in saved['findings'] if f['severity'] == 'error'] == ['QUOTA_ABOVE_MAXIMUM']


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
