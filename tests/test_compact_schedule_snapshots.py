"""Stored snapshot reuse stops at the boundary of one read-only Schedule response."""
from collections import Counter
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.engine.result import IteratorResult, SimpleResultMetaData

from apps.api import serialization, snapshots
from apps.api.services import duty_types, wishes, workspace_detail
from apps.api.serialization import compact_shifts_payload, fast_json_bytes, schedule_projection


DUTY = '{"name":"Café","definition":{"mandatory_compensation":{"minutes":30},"tags":[]}}'
SERIES = '{"definition":{"days":[]}}'


def selected(monkeypatch, pairs):
    """Already fetched mapped columns and links, with no SQL execution."""
    keys = ('id', 'workspace_id', 'assignment_type_id', 'type_snapshot', 'series_snapshot', 'attributes')
    values = [(str(i), 'w', str(i % 2), duty, series, '{"tags":[]}') for i, (duty, series) in enumerate(pairs)]
    db = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name='sqlite')),
                         execute=lambda query: IteratorResult(SimpleResultMetaData(keys), iter(values)))
    monkeypatch.setattr(snapshots, '_shift_id_chunks', lambda db, ids, **kwargs: [ids])

    def links(db, ids, **kwargs):
        for sid in ids:
            for pid in ('z', 'a'):
                yield sid, None, dict(person_id=pid, start='2026-10-04T08:00:00+00:00', source='private')

    monkeypatch.setattr(snapshots, '_sqlite_shift_link_rows', links)
    return db


def test_read_reuses_only_identical_snapshot_text_and_preserves_mutable_defaults(monkeypatch):
    other = DUTY.replace('Café', 'Day')
    pairs = [(DUTY, SERIES), (other, 'null'), (DUTY, SERIES), (DUTY, 'null')]
    db = selected(monkeypatch, pairs)
    calls = Counter()

    def decode(raw):
        calls[raw] += 1
        return json.loads(raw)

    monkeypatch.setattr(snapshots, 'json', SimpleNamespace(loads=decode))
    rows = snapshots.full_shifts(db, 'w', shared=True)
    assert calls == {DUTY: 1, other: 1, SERIES: 1, 'null': 1, '{"tags":[]}': 4}
    assert rows[0]['type_snapshot'] is rows[2]['type_snapshot']
    assert rows[0]['series_snapshot'] is rows[2]['series_snapshot']
    assert rows[0]['type_snapshot'] is not snapshots.full_shifts(db, 'w', shared=True)[0]['type_snapshot']
    for ordinary in (snapshots.full_shifts(db, 'w'), snapshots.shift_records(db, db.execute(None))):
        assert fast_json_bytes(rows) == fast_json_bytes(ordinary)
        ordinary[0]['type_snapshot']['definition']['tags'].append('changed')
        ordinary[0]['series_snapshot']['definition']['days'].append(1)
        assert ordinary[2] == rows[2]
    rows[0]['attributes']['tags'].append('changed')
    assert rows[2]['attributes']['tags'] == []


def test_distinct_and_typed_values_keep_their_order_and_exact_representation(monkeypatch):
    typed = json.loads(DUTY)
    reversed_keys = dict(reversed(typed.items()))
    pairs = [(DUTY, None), (typed, SERIES), (json.dumps(typed), '{}'), (reversed_keys, json.loads(SERIES))]
    db = selected(monkeypatch, pairs)
    rows = snapshots.full_shifts(db, 'w', shared=True)
    assert rows[1]['type_snapshot'] is typed
    assert rows[3]['type_snapshot'] is reversed_keys
    assert rows[0]['type_snapshot'] is not rows[2]['type_snapshot']
    actual = compact_shifts_payload({'shifts': rows}, shared=True)
    expected = compact_shifts_payload({'shifts': snapshots.full_shifts(db, 'w')})
    assert fast_json_bytes(actual) == fast_json_bytes(expected)
    assert [row['_t'] for row in actual['shifts']] == [0, 0, 0, 1]


def test_compact_interns_final_identities_per_table_with_ordered_byte_fallback(monkeypatch):
    a = {'a': False, 'b': 0}
    b = dict(reversed(a.items()))
    same = dict(a)
    types = [a, b, same, a, same, {'a': 0, 'b': 0}, {'a': False, 'b': 0.0}]
    data = {'shifts': [{'id': str(i), 'type_snapshot': value, 'series_snapshot': a if i else b}
                       for i, value in enumerate(types)]}
    expected = fast_json_bytes(compact_shifts_payload(data))
    calls = []

    def encode(value):
        calls.append(id(value))
        return fast_json_bytes(value)

    monkeypatch.setattr(serialization, 'fast_json_bytes', encode)
    result = compact_shifts_payload(data, shared=True)
    assert calls == [id(a), id(b), id(b), id(a), id(same), id(types[-2]), id(types[-1])]
    assert [row['_t'] for row in result['shifts']] == [0, 1, 0, 0, 0, 2, 3]
    assert [row['_s'] for row in result['shifts']] == [0, 1, 1, 1, 1, 1, 1]
    assert fast_json_bytes(result) == expected


@pytest.mark.parametrize('role', ['coordinator', 'programme_lead'])
@pytest.mark.parametrize('typed', [False, True])
def test_schedule_bytes_after_labels_permissions_and_wishes(monkeypatch, role, typed):
    actor = SimpleNamespace(permits=lambda *roles: role in roles)
    pairs = [(DUTY, SERIES), (DUTY, SERIES), (DUTY, None)]
    if typed:
        pairs = [(json.loads(duty), json.loads(series) if series else None) for duty, series in pairs]
    db = selected(monkeypatch, pairs)

    def response(shared):
        source = snapshots.full_shifts(db, 'w', shared=shared)
        source[2]['cancelled'] = True
        rows = snapshots.project_draft_type_labels(db, SimpleNamespace(status='draft'), source,
                                                   live_types={'0': {'name': 'Café'}, '1': {'name': 'Night'}})
        data = {'shifts': duty_types.visible_shifts(actor, rows),
                'workspace': {'starts_on': '2026-10-04', 'ends_on': '2026-10-05',
                              'validation': {'coverage': [{'scheduled': 1, 'availability_basis': 'private'}]}},
                'wishes': [dict(id='wish', person_id='a', kind='prefer_off',
                                first_day='2026-10-04', last_day='2026-10-04')]}
        wishes.planner_effects(data, 'UTC')
        assert [p['person_id'] for p in data['shifts'][0]['participants']] == ['a', 'z']
        assert [s['participants'][0]['wish_effects'] for s in data['shifts']] == [
            [{'wish_id': 'wish', 'effect': 'against'}], [{'wish_id': 'wish', 'effect': 'against'}], []]
        assert all(row['type_snapshot'] == json.loads(DUTY) for row in source)
        return fast_json_bytes(compact_shifts_payload(schedule_projection(data), shared=shared))

    expected = response(False)
    result = response(True)
    assert result == expected
    assert (b'mandatory_compensation' in result) == (role == 'coordinator')
    assert b'private' not in result and b'series_snapshot' not in result
    assert [t['name'] for t in json.loads(result)['_shift_wire']['types']] == ['Café', 'Night']


@pytest.mark.parametrize('raw', ['{"bad"', '{"n":NaN}'])
def test_invalid_snapshot_still_fails(monkeypatch, raw):
    db = selected(monkeypatch, [(DUTY, SERIES), (raw, SERIES)])
    errors = []
    for shared in (False, True):
        with pytest.raises(ValueError) as error:
            compact_shifts_payload({'shifts': snapshots.full_shifts(db, 'w', shared=shared)}, shared=shared)
        errors.append((error.type, str(error.value)))
    assert errors[0] == errors[1]


def test_compact_schedule_get_shares_only_on_the_read_only_path(h, monkeypatch):
    from tests.unit_seed import fast_lifecycle, fast_shift, fast_workspace

    workspace = fast_shift(h, fast_workspace(h))['workspace']
    workspace = fast_shift(h, workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']
    fast_lifecycle(h, workspace, 'validate')
    client = h.client('coordinator')
    path = f"/api/workspaces/{workspace['id']}?view=schedule"
    shared = []

    def observe(db, workspace_id, **options):
        rows = snapshots.full_shifts(db, workspace_id, **options)
        shared.append(rows[0]['type_snapshot'] is rows[1]['type_snapshot'])
        return rows

    monkeypatch.setattr(workspace_detail, 'full_shifts', observe)
    # Warm the fingerprint independently of the three byte-cache entries below.
    assert client.get(f"/api/workspaces/{workspace['id']}?view=compact").status_code == 200
    plain = client.get(path)
    full = client.get(f"/api/workspaces/{workspace['id']}?wire=compact")
    compact = client.get(path + '&wire=compact')
    assert plain.status_code == full.status_code == compact.status_code == 200
    assert shared == [False, False, True]
    assert compact.content == fast_json_bytes(compact_shifts_payload(plain.json()))
    assert len({r.headers['etag'] for r in (plain, full, compact)}) == 3
    cached = client.get(path, headers={'X-Shift-Wire': 'compact', 'If-None-Match': compact.headers['etag']})
    assert cached.status_code == 304 and not cached.content
    assert shared == [False, False, True]
