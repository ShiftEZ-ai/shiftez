"""Session imports check the completed draft once, regardless of batch size."""
import json
import os
from pathlib import Path

import pytest

from apps.api.services import planning
from packages.domain.fix_list_delta import list_digest
from tests.test_backend_scale import measure, post, scale_department
from tests.test_bulk_draft_session_creation import creation


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('count', [10, 500])
def test_bulk_session_creation_checks_the_draft_once(request, database, count, monkeypatch):
    h = request.getfixturevalue(database)
    workspace, _, _, _ = scale_department(h, assigned=False)
    h.client('coordinator')
    calls = []
    original = planning.revalidate

    def revalidate(*args, **kwargs):
        calls.append(args[1].id)
        return original(*args, **kwargs)

    monkeypatch.setattr(planning, 'revalidate', revalidate)
    result, metrics = measure(h, f'bulk-create-{count}', lambda: post(h, 'bulk.apply', {
        'items': [creation(h, workspace) for _ in range(count)], 'reason': 'Synthetic batch performance'}))
    metrics['revalidations'] = len(calls)
    metrics['reply_bytes'] = len(json.dumps(result, separators=(',', ':')).encode())
    if label := os.getenv('B5_MEASURE'):
        Path(f'.run/b5-{label}-{database}-{count}.json').write_text(json.dumps(metrics, indent=2) + '\n')
    assert result['counts']['changed'] == count
    detail = h.detail(workspace)
    assert len(detail['shifts']) == 768 + count
    assert len(calls) == 1, metrics
    assert sum(metrics['sql'].values()) <= 300, metrics
    assert sum(len(row['issues']) for row in result['items']) <= count * 3, metrics
    replies = [reply for item in result['items'] for reply in item['results']]
    for field in ('health', 'issues', 'fix_list_delta'):
        assert sum(field in reply for reply in replies) == 1, field
    assert 'fix_list' not in result and not any('fix_list' in reply for reply in replies)
    # The delta names the canonical causes the batch changed; the causes themselves stay on the whole list.
    canonical_list = h.client('coordinator').get(f"/api/workspaces/{workspace['id']}/fix-list?view=lean").json()
    saved = [({key: value for key, value in cause.items() if key != 'new'}, cause['new']) for cause in canonical_list['causes']]
    fixes = replies[0]['fix_list_delta']
    assert fixes['new'] and {row['id'] for row, new in saved if new} == {*fixes['new']}
    # This draft had no check before, so no page holds a list to patch: the reply has only the digest of the first one.
    assert fixes['lean_patch']['base'] is None and not fixes['lean_patch']['rows']
    assert fixes['lean_patch']['result'] == list_digest(saved)
    assert fixes['summary']['must'] == canonical_list['summary']['must']
    # The fixed allowance includes the 768-session draft's existing issue/impact metadata.
    assert metrics['reply_bytes'] <= 3_000_000 + count * 20_000, metrics
