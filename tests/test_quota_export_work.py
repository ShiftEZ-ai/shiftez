"""A draft without commitments is refused its commitment export from its rules alone."""
import pytest

from apps.api import models as m
from apps.api.db import transaction

QUOTA = {'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties',
         'comparison': 'maximum', 'amount': 3}


def test_a_rota_without_commitments_is_told_before_it_is_checked(h, monkeypatch):
    w = h.shift(h.workspace())['workspace']
    path = f"/api/workspaces/{w['id']}/quotas?format=json"
    from apps.api import snapshots
    from apps.api.services import planning
    with monkeypatch.context() as patch:
        patch.setattr(planning, 'command_evaluate', lambda *args, **kwargs: pytest.fail('checked a rota without commitments'))
        patch.setattr(snapshots, 'workspace_shifts', lambda *args, **kwargs: pytest.fail('read the duties of a rota without commitments'))
        assert h.get('coordinator', path, status=404)['error']['code'] == 'QUOTA_REPORT_NOT_AVAILABLE'
        h.get('staff', path, status=403)
    # A rule approved after the last check counts at once, whether or not the saved check has a report.
    h.policy(QUOTA)
    fresh = h.get('coordinator', path)
    assert fresh['rows'] and fresh['complete']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        row.validation = {**(row.validation or {}), 'quota_report': {'rows': []}}
    assert h.get('coordinator', path)['rows'] == fresh['rows']
