from apps.api.services import read_projections
from packages.domain.input_manifest import digest


class _Connection:
    info = {}


class _Database:
    def __init__(self):
        self.info = {}
        self.new = False
        self.dirty = False
        self.queries = 0

    def connection(self):
        return _Connection()

    def execute(self, _statement):
        self.queries += 1
        return []


def test_cached_reuses_transaction_value_after_default_audience_resolution(monkeypatch):
    db = _Database()
    builds = []
    monkeypatch.setattr(read_projections, '_store', lambda *args, **kwargs: None)

    def build(workspace_id):
        builds.append(workspace_id)
        return {'workspace_id': workspace_id, 'value': len(builds)}

    first = read_projections.cached(db, ['workspace-1'], 'summary', {'workspace-1': 'stamp-1'}, build)
    second = read_projections.cached(db, ['workspace-1'], 'summary', {'workspace-1': 'stamp-1'}, build,
                                    audience=digest(None))

    assert first == second == {'workspace-1': {'workspace_id': 'workspace-1', 'value': 1}}
    assert builds == ['workspace-1']
    assert db.queries == 1


def test_cached_rebuilds_when_stamp_changes(monkeypatch):
    db = _Database()
    builds = []
    monkeypatch.setattr(read_projections, '_store', lambda *args, **kwargs: None)

    def build(workspace_id):
        builds.append(workspace_id)
        return len(builds)

    read_projections.cached(db, ['workspace-1'], 'summary', {'workspace-1': 'stamp-1'}, build)
    result = read_projections.cached(db, ['workspace-1'], 'summary', {'workspace-1': 'stamp-2'}, build)

    assert result == {'workspace-1': 2}
    assert builds == ['workspace-1', 'workspace-1']
    assert db.queries == 2
