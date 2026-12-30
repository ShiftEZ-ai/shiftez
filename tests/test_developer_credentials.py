from types import SimpleNamespace

import pytest

from apps.api.auth import digest
from apps.api.errors import Problem
from apps.api.services import developer_credentials


class _Rows:
    def all(self):
        return []


class _DB:
    def __init__(self, app):
        self.app = app
        self.info = {}
        self.added = []

    def scalar(self, query):
        return self.app

    def scalars(self, query):
        return _Rows()

    def add(self, row):
        if getattr(row, "id", None) is None:
            row.id = "00000000-0000-0000-0000-000000000001"
        self.added.append(row)

    def flush(self):
        return None


def _actor():
    return SimpleNamespace(identity_id="00000000-0000-0000-0000-000000000002",
                           organisation_id="00000000-0000-0000-0000-000000000003",
                           department_id="00000000-0000-0000-0000-000000000004",
                           roles=frozenset({"admin"}), permits=lambda *roles: "admin" in roles)


def test_scopes_reject_unknown_values():
    assert developer_credentials._scopes(["schedule.read"]) == ["schedule.read"]
    with pytest.raises(Problem, match="supported"):
        developer_credentials._scopes(["tenant.root"])


def test_issue_returns_secret_once_and_stores_only_sha256():
    app = SimpleNamespace(id="00000000-0000-0000-0000-000000000005", organisation_id=_actor().organisation_id,
                          department_id=_actor().department_id, kind="service_token", name="Automation",
                          scopes=["schedule.read"], redirect_uris=[], client_id=None, revoked_at=None,
                          created_at=None, revision=1)
    db = _DB(app)
    result = developer_credentials.issue(db, _actor(), app.id)
    credential = next(row for row in db.added if row.__class__.__name__ == "DeveloperCredentialVersion")
    assert result["revealed_once"] is True
    assert result["secret"]
    assert result["secret"] not in credential.secret_hash
    assert credential.secret_hash == digest(result["secret"])
    assert result["prefix"] == result["secret"][:10]
