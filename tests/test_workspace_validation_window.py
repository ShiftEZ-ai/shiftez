"""A window reads the retained evidence without computing the whole rota's score."""
from copy import deepcopy
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.services import former_staff, read_projections, rota_summary, workspace_detail
from packages.contracts.schemas import WorkspacePartQuery
from packages.domain.coverage import COUNTED_SESSIONS, PENDING_ASSIGNMENT_COVERAGE
from tests.test_schedule_score import coverage, warning
from tests.test_validation_score_wave2_equivalence import _rich_department


@pytest.fixture
def window():
    org = SimpleNamespace(timezone='UTC', input_revision=3, availability_revision=4)
    department = SimpleNamespace(organisation_id='org', leave_reason_display='none')
    db = SimpleNamespace(info={}, get=lambda model, key: {m.Organisation: org, m.Department: department}[model],
                         scalars=lambda query: ['first', 'second'])
    actor = Actor('reader', 'dept', 'org', 'Reader', frozenset({'staff'}), None, 'session')
    workspace = SimpleNamespace(id='draft', revision=2, department_id='dept', status='draft',
                                base_publication_id=None, archived_at=None, validation=None)
    settings = SimpleNamespace(workspace_read_page_size=1, workspace_read_max_days=7)

    def page(offset):
        query = WorkspacePartQuery(part='validation', start=date(2026, 10, 1), end=date(2026, 10, 8), offset=offset)
        return workspace_detail.part(db, actor, workspace, query, settings)

    return db, workspace, page


def test_retained_pages_match_full_check_without_score_work(window, monkeypatch):
    db, workspace, page = window
    workspace.validation = {
        'scope': 'command_changes', 'evaluated_at': '2026-10-01T00:00:00Z',
        'findings': [{**warning(None, 'a', 'UNAVAILABLE'), 'shift_id': 'second', 'message': 'Leave type'},
                     {**warning(None, 'b'), 'shift_id': 'outside'},
                     {**warning(None, 'c'), 'detail': {'affected_shift_ids': ['first']}},
                     warning(None, 'd')],
        'coverage': [coverage('second', 2, 1, 0), coverage('outside', 8, 1, 1), coverage('first', 1, 1, 1)],
    }
    stored = deepcopy(workspace.validation)
    data = _rich_department(n_people=6, n_days=8, shifts_per_day=1)
    expected = rota_summary.schedule_score(data, rota_summary.evaluate(data, _skip_rounds=True))
    snapshot = Mock(return_value=data)
    cache = Mock(side_effect=lambda db, ids, kind, stamps, build, **kw: {wid: build(wid) for wid in ids})
    evaluate = Mock(wraps=rota_summary.evaluate)
    score = Mock(wraps=rota_summary.schedule_score)
    monkeypatch.setattr(rota_summary, 'domain_snapshot', snapshot)
    monkeypatch.setattr(read_projections, 'cached', cache)
    monkeypatch.setattr(rota_summary, 'evaluate', evaluate)
    monkeypatch.setattr(rota_summary, 'schedule_score', score)

    full = rota_summary.workspace_validation(db, workspace)
    assert full['score'] == expected
    with monkeypatch.context() as reference:
        reference.setattr(rota_summary, 'workspace_validation', lambda *args, **kw: full)
        pages = [page(offset) for offset in range(4)]
    assert [row['person_id'] for p in pages for row in p['items']] == ['a', 'c', 'd']
    assert pages[0]['items'][0]['message'] == 'On leave or away'
    assert [row['shift_id'] for p in pages for row in p['coverage']] == ['second', 'first']
    work = (snapshot, cache, evaluate, score)
    assert [call.call_count for call in work] == [1, 1, 1, 1]
    for call in work:
        call.reset_mock()
    assert [page(offset) for offset in range(4)] == pages
    assert [call.call_count for call in work] == [0, 0, 0, 0]
    assert workspace.validation == stored


@pytest.mark.parametrize('revision, counted', [(3, ['first']), (2, [])])
def test_pending_projection_precedes_score_opt_out(window, revision, counted):
    db, workspace, page = window
    refreshed = coverage('first', 1, 1, 1)
    workspace.validation = {
        'scope': 'command_changes', 'display_pending': True, 'coverage': [coverage('first', 1, 1, 0)],
        PENDING_ASSIGNMENT_COVERAGE: [refreshed], COUNTED_SESSIONS: {'inputs': [revision, 4], 'shift_ids': ['first']},
    }
    assert page(0)['coverage'] == [refreshed]
    assert rota_summary.workspace_validation(db, workspace, include_score=False)['counted_shift_ids'] == counted


def test_empty_stale_and_live_amendment_windows(window, monkeypatch):
    db, workspace, page = window
    assert page(0)['items'] == []
    workspace.validation = {'scope': 'command_changes', 'stale_shift_ids': ['first'], 'findings': [warning(None, 'b')]}
    assert page(0)['items'] == [warning(None, 'b')]
    workspace.base_publication_id = 'base'
    summary = Mock(return_value=('current', {'findings': [warning(None, 'a')]}, [], None))
    monkeypatch.setattr(rota_summary, 'summary_check', summary)
    assert page(0)['items'] == [warning(None, 'a')]
    summary.assert_called_once_with(db, workspace, include_shifts=False, current_fingerprint=None)


def test_published_window_still_relabels_removed_staff(window, monkeypatch):
    _, workspace, page = window
    workspace.status = 'published'
    workspace.validation = {'fix_list_context': {'people': {'a': 'Synthetic'}},
                            'findings': [{**warning(None, 'a'), 'message': 'Synthetic needs rest'}]}
    monkeypatch.setattr(former_staff, 'left', lambda db, people: {'a': 'Former staff'})
    assert page(0)['items'][0]['message'] == 'Former staff needs rest'
