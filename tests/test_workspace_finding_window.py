"""Window selection on already available validation evidence, without a database."""
from copy import deepcopy
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.services import rota_summary, workspace_detail
from packages.contracts.schemas import WorkspacePartQuery


@pytest.fixture
def window(monkeypatch):
    org = SimpleNamespace(timezone='America/New_York')
    dept = SimpleNamespace(leave_reason_display='none')
    db = SimpleNamespace(info={}, get=lambda model, key: {m.Organisation: org, m.Department: dept}[model],
                         scalars=lambda query: ['night', 'peer', 'other'])
    actor = Actor('reader', 'dept', 'org', 'Reader', frozenset({'staff'}), None, 'session')
    workspace = SimpleNamespace(id='draft', status='draft', revision=2, validation={})
    settings = SimpleNamespace(workspace_read_page_size=2, workspace_read_max_days=7)
    monkeypatch.setattr(rota_summary, 'workspace_validation', lambda db, workspace, **kw: workspace.validation)
    return db, actor, workspace, settings


def test_only_direct_hits_skip_observation_expansion(window, monkeypatch):
    db, actor, workspace, settings = window
    query = WorkspacePartQuery(part='validation', start=date(2027, 3, 1), end=date(2027, 3, 2))
    shifts, lo, hi, _ = workspace_detail._window(db, actor, workspace, query, settings)
    direct = {'shift_id': 'night', 'detail': {'derived_findings': [{'shift_id': 'outside'}]}}
    child = {'shift_id': 'outside', 'detail': {'derived_findings': [{'shift_id': 'peer'}]}}
    affected = {'shift_id': None, 'detail': {'affected_shift_ids': ['other']}}
    missed = {'shift_id': 'outside'}
    workspace.validation = {'findings': [direct, child, missed, affected], 'coverage': [missed]}
    related = Mock(wraps=workspace_detail._related)
    monkeypatch.setattr(workspace_detail, '_related', related)

    rows, coverage, own = workspace_detail._checks(db, workspace, shifts, lo, hi)

    assert rows == [direct, child, affected]
    assert coverage == []
    assert own == {'night', 'peer', 'other', 'outside'}
    assert [call.args[0] for call in related.call_args_list] == [child, missed, affected]


@pytest.mark.parametrize('day,hours', [(date(2027, 3, 14), 23), (date(2027, 11, 7), 25)])
def test_window_pages_keep_observation_bounds_and_disclosure(window, day, hours):
    db, actor, workspace, settings = window
    query = WorkspacePartQuery(part='validation', start=day, end=day + timedelta(days=1))
    _, lo, hi, _ = workspace_detail._window(db, actor, workspace, query, settings)
    hour = timedelta(hours=1)
    assert hi - lo == hours * hour
    overnight = {'start': (lo - hour).isoformat(), 'end': (lo + hour).isoformat()}
    before = {**overnight, 'end': lo.isoformat()}
    after = {'start': hi.isoformat(), 'end': (hi + hour).isoformat()}
    tail = {**after, 'start': (hi - hour).isoformat()}
    leave = {'code': 'UNAVAILABLE', 'shift_id': 'night', 'message': 'Leave type', 'leave': {'type': 'Study'}, **before}
    nested = {'shift_id': 'outside', 'detail': {'derived_findings': [
        {'detail': {'derived_findings': [{'detail': {'affected_shift_ids': ['peer']}}]}}]}}
    inherited = {'shift_id': 'outside', 'detail': {'derived_findings': [{'detail': {}, **overnight}]}}
    unlocated = {'shift_id': None}
    coverage = [{'shift_id': 'night', **overnight}, {'shift_id': 'peer'}, {'shift_id': 'other'}]
    workspace.validation = {
        'findings': [leave, inherited, before, nested, overnight, after, unlocated, tail],
        'coverage': [coverage[0], {'shift_id': 'outside'}, coverage[1], {'shift_id': 'peer', **after}, coverage[2]],
    }
    saved = deepcopy(workspace.validation)
    first, middle, last = [workspace_detail.part(db, actor, workspace, query.model_copy(update={'offset': offset}), settings)
                           for offset in (0, 2, 4)]

    assert first['items'] == [{'code': 'UNAVAILABLE', 'shift_id': 'night', 'message': 'On leave or away', **before}, nested]
    assert middle['items'] == [overnight, unlocated]
    assert last['items'] == [tail]
    assert first['coverage'] == coverage[:2] and middle['coverage'] == coverage[2:] and last['coverage'] == []
    assert first['total'] == middle['total'] == last['total'] == 5
    assert first['coverage_total'] == middle['coverage_total'] == last['coverage_total'] == 3
    assert first['has_more'] and first['coverage_has_more']
    assert middle['has_more'] and not middle['coverage_has_more']
    assert not last['has_more'] and not last['coverage_has_more']
    assert workspace.validation == saved


def test_edit_still_checks_children_for_a_changed_peer(window, monkeypatch):
    db, actor, workspace, settings = window
    query = WorkspacePartQuery(part='edit', start=date(2027, 3, 1), end=date(2027, 3, 2))
    sessions = [{'id': 'night', 'double_booking_conflicts': [{'other_shift_id': 'peer'}]},
                {'id': 'peer'}, {'id': 'other'}]
    monkeypatch.setattr(workspace_detail, 'compact', lambda *args: {})
    monkeypatch.setattr(workspace_detail, '_sessions', lambda *args: sessions)
    monkeypatch.setattr(workspace_detail, '_labelled', lambda db, actor, workspace, rows, *args: (rows, []))
    grouped = {'shift_id': 'other', 'detail': {'derived_findings': [{'shift_id': 'peer'}]}}
    workspace.validation = {'findings': [{'shift_id': 'other'}, grouped, {'shift_id': 'peer'}, {}],
                            'coverage': [{'shift_id': 'other'}, {'shift_id': 'peer'}]}
    saved = deepcopy((sessions, workspace.validation))

    result = workspace_detail.edited(db, actor, workspace, query, settings, ['night'])

    assert result['shift_ids'] == ['night', 'peer']
    assert result['items'] == sessions[:2]
    assert result['findings'] == [grouped, {'shift_id': 'peer'}, {}]
    assert result['coverage'] == [{'shift_id': 'peer'}]
    assert (sessions, workspace.validation) == saved
