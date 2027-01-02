"""Cache-only event windows, with the snapshot and currency reads supplied in memory."""
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.api.services import events, read_projections, staffing
from tests.rota_strategies import DEPARTMENT, snapshot


@pytest.fixture
def draft(monkeypatch):
    rule = {'kind': 'rest_after_duty_run', 'assignment_type_ids': ['day'], 'run_days': 31, 'hours': 168}
    source = snapshot(dict(zone='Europe/London', first='2027-03-27', people=2, duties=[[0, 'day']],
                           rules=[[rule, None]], leave=[], placed=[], cover={'day': [1, 1]}))
    workspace = SimpleNamespace(**source['workspace'], revision=1)
    actor = SimpleNamespace(department_id=DEPARTMENT, organisation_id=source['organisation']['id'],
                            permits=lambda *roles: 'coordinator' in roles)
    monkeypatch.setattr(staffing, '_STAFFING_INDEX_CACHE', OrderedDict())
    monkeypatch.setattr(staffing, '_WHY_SOURCE_CACHE', OrderedDict())
    monkeypatch.setattr(staffing, 'domain_snapshot', Mock(side_effect=lambda *a, **kw: source.copy()))
    monkeypatch.setattr(read_projections, 'input_stamp', lambda *a: None)
    monkeypatch.setattr(staffing, '_snapshot_event_window', Mock(wraps=staffing._snapshot_event_window))
    monkeypatch.setattr(staffing, '_has_recurring_blocking_events', Mock(return_value=True))
    monkeypatch.setattr(staffing, 'occurrences_unchanged_since', Mock(return_value=False))
    return source, workspace, actor


def test_no_blockers_skip_only_the_cached_window(draft):
    source, workspace, actor = draft
    db = SimpleNamespace(scalar=lambda query: None)
    key = (lambda: db, lambda: db)
    uncached = staffing._get_staffing_bundle(db, actor, workspace, precomputed_key=(None, None))
    assert not staffing._STAFFING_INDEX_CACHE
    currency = (key, (None, [DEPARTMENT], None, False, False))
    cold = staffing._get_staffing_bundle(db, actor, workspace, precomputed_key=currency)
    assert staffing._get_staffing_bundle(db, actor, workspace, precomputed_key=currency) is cold
    assert cold['source'] == uncached['source']
    assert cold['department_people'] == frozenset(source['people'])
    staffing._snapshot_event_window.assert_not_called()
    assert cold['event_window'] is None and cold['has_recurring_events'] is False
    staffing._has_recurring_blocking_events.assert_not_called()
    staffing.occurrences_unchanged_since.assert_not_called()


@pytest.mark.parametrize('meta', [
    None, (None, [DEPARTMENT]), (None, [DEPARTMENT], None),
    (None, [DEPARTMENT], None, False), (None, [DEPARTMENT], None, None, False),
])
def test_incomplete_or_unknown_currency_keeps_window(draft, meta):
    _, workspace, actor = draft
    db = SimpleNamespace(scalar=lambda query: None)
    key = (lambda: db, lambda: db)
    entry = staffing._get_staffing_bundle(db, actor, workspace, precomputed_key=(key, meta))
    assert entry['event_window'] is not None
    staffing._snapshot_event_window.assert_called_once()


@pytest.mark.parametrize('local_date', [None, '2027-03-27'])
def test_recurring_preserves_padded_window_and_rechecks(draft, local_date):
    source, workspace, actor = draft
    db = SimpleNamespace(scalar=lambda query: None)
    key = (lambda: db, lambda: db)
    currency = (key, (local_date, [DEPARTMENT], None, True, False))
    # 41 local days either side of the draft cross the British summer time boundary.
    expected = ('2027-02-14T00:00:00+00:00', '2027-05-11T23:00:00+00:00')
    cold = staffing._get_staffing_bundle(db, actor, workspace, precomputed_key=currency)
    assert cold['has_recurring_events'] is True and cold['event_window'] == expected
    if local_date:
        staffing._has_recurring_blocking_events.assert_not_called()
    else:
        staffing._has_recurring_blocking_events.assert_called_once_with(db, [DEPARTMENT], expected)
    source['quota_context'] = {'start': '2026-01-01T00:00:00+00:00', 'end': '2028-01-01T00:00:00+00:00'}
    rebuilt = staffing._get_staffing_bundle(db, actor, workspace, precomputed_key=currency)
    staffing.occurrences_unchanged_since.assert_called_once_with(db, workspace, cold['cached_at'], expected)
    assert rebuilt['event_window'] == (source['quota_context']['start'], source['quota_context']['end'])


@pytest.mark.parametrize(('expiry', 'hint'), [
    (None, {}), (123, {}), (None, {'event_local_date': '2027-03-27'}),
])
def test_why_window_follows_both_existing_currency_signals(draft, monkeypatch, expiry, hint):
    source, workspace, actor = draft
    department = SimpleNamespace(revision=1, catalogue_revision=1)
    organisation = SimpleNamespace(id=actor.organisation_id, revision=1, input_revision=1, availability_revision=1)
    db = Mock(new=set(), dirty=set(), deleted=set(), info={}, bind=None)
    db.in_nested_transaction.return_value = False
    db.get_bind.return_value = None
    db.execute.return_value.one.return_value = (department, organisation, True)
    monkeypatch.setattr(staffing, 'scoped', lambda *args, **kw: workspace)
    refs = (lambda: db, lambda: db)
    monkeypatch.setattr(staffing, '_engine_refs', lambda db: refs)
    monkeypatch.setattr(staffing, 'context_draft_hint', lambda *a: {})
    monkeypatch.setattr(staffing, 'hint_with_event_local_date', lambda *a: hint)
    monkeypatch.setattr(events, 'projection_expiry', lambda *a: expiry)
    value = SimpleNamespace(workspace_id=workspace.id, expected_revision=workspace.revision)
    first = staffing.prepare_why(db, actor, value)
    second = staffing.prepare_why(db, actor, value)
    assert first[0]['shifts'] == source['shifts']
    assert ({k: v for k, v in second[0].items() if k != '_why_entry'}, second[1]) == (
        {k: v for k, v in first[0].items() if k != '_why_entry'}, first[1])
    if expiry or hint:
        [entry] = staffing._WHY_SOURCE_CACHE.values()
        assert second[0]['_why_entry'] is entry and first[0]['_why_entry'] is not entry
        assert entry['has_recurring_events'] and entry['event_window']
        staffing.occurrences_unchanged_since.assert_called_once()
        assert staffing._snapshot_event_window.call_count == staffing.domain_snapshot.call_count == 2
    else:
        assert second[0]['_why_entry'] is first[0]['_why_entry']
        staffing.occurrences_unchanged_since.assert_not_called()
        staffing.domain_snapshot.assert_called_once()
        staffing._snapshot_event_window.assert_not_called()
