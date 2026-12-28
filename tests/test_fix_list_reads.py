"""A Fix list read builds the Fix list only, not the summary projections beside it."""
import pytest

from packages.domain import rota_summary as domain


def test_fix_list_reads_skip_the_projections_beside_it(h, monkeypatch):
    w = h.shift(h.workspace(), people=[])['workspace']
    base = f"/api/workspaces/{w['id']}"
    expected = h.get('coordinator', f'{base}/summary')['fix_list']
    monkeypatch.setattr(domain, 'requirement_references', lambda *args: pytest.fail('the Fix list built every requirement reference'))
    assert expected['causes']
    assert h.get('coordinator', f'{base}/fix-list') == expected
    assert h.get('coordinator', f'{base}/fix-list?view=lean')['fingerprint'] == expected['fingerprint']
    assert h.client('coordinator').get(f'{base}/fix-list/export').status_code == 200
    h.get('staff', f'{base}/fix-list', status=403)
