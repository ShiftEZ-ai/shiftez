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
