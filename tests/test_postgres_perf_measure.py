"""Static parser and redaction guards for the read-only PostgreSQL collector."""

import json

import pytest

from scripts import postgres_perf_measure
from scripts.postgres_perf_measure import (
    ACKNOWLEDGEMENT,
    CollectionRefusal,
    _optional_query,
    _plan_fingerprint,
    collect_database,
    load_fingerprints,
    validate_database_url,
    validate_gate,
    validate_select,
)


def test_gate_accepts_dev_and_rejects_production_or_december():
    assert validate_gate("dev-nov", "LEAD-PERFORMANCE", ACKNOWLEDGEMENT) == ("dev-nov", "LEAD-PERFORMANCE")
    with pytest.raises(CollectionRefusal):
        validate_gate("dev-nov", "LEAD-PERFORMANCE", "")
    for target in ("production", "dev-december", "qa-2026-12"):
        with pytest.raises(CollectionRefusal):
            validate_gate(target, "LEAD-PERFORMANCE", ACKNOWLEDGEMENT)


def test_select_gate_rejects_writes_and_december_literals():
    with pytest.raises(CollectionRefusal):
        validate_select("UPDATE public.people SET name = 'x'")
    with pytest.raises(CollectionRefusal):
        validate_select("SELECT * FROM public.shifts WHERE starts_at >= '2026-12-01'")


def test_fingerprint_manifest_requires_approval_and_safe_select(tmp_path):
    path = tmp_path / "fingerprints.json"
    path.write_text(json.dumps({"fingerprints": [{"name": "calendar_feed", "approved": True,
                                                    "sql": "SELECT id FROM public.shifts LIMIT 10"}]}), encoding="utf-8")
    assert load_fingerprints(path)[0]["name"] == "calendar_feed"


def test_plan_fingerprint_drops_predicates_and_keeps_shape():
    result = _plan_fingerprint({"Plan": {"Node Type": "Index Scan", "Filter": "name = 'secret'",
                                          "Actual Rows": 2, "Plans": []}})
    assert result["nodes"] == [{"node_type": "Index Scan", "actual_rows": 2}]
    assert "secret" not in json.dumps(result)


class Transaction:
    """PostgreSQL's savepoint rules: any error, including an unknown savepoint, refuses everything until a rollback."""
    description = [("backends",)]

    def __init__(self):
        self.savepoints, self.aborted = [], False

    def execute(self, sql):
        rollback = sql.startswith("ROLLBACK TO SAVEPOINT ")
        name = sql.rsplit(" ", 1)[-1]
        if self.aborted and not rollback:
            raise RuntimeError("current transaction is aborted")
        if sql.startswith("SAVEPOINT "):
            self.savepoints.append(name)
        elif sql == "SELECT fails" or (rollback or sql.startswith("RELEASE ")) and name not in self.savepoints:
            self.aborted = True
            raise RuntimeError(sql)
        elif rollback:
            self.aborted = False
        elif sql.startswith("RELEASE "):
            self.savepoints.remove(name)

    def fetchall(self):
        return [(3,)]


def test_a_failed_optional_query_leaves_the_transaction_usable():
    cursor = Transaction()
    assert _optional_query(cursor, "SELECT fails") == (None, {"kind": "RuntimeError"})
    assert not cursor.aborted and cursor.savepoints == []
    assert _optional_query(cursor, "SELECT works") == ({"backends": 3}, None)
    assert not cursor.aborted and cursor.savepoints == []


@pytest.mark.postgres
def test_a_failed_optional_query_is_a_warning_in_a_complete_snapshot(pg, monkeypatch):
    monkeypatch.setattr(postgres_perf_measure, "ACTIVITY_SQL", "SELECT 1 / 0 AS backends")
    snapshot = collect_database(validate_database_url(pg.settings.database_url), 5, 2_000,
                                [{"name": "one", "sql": "SELECT 1"}], {"status": "not_exposed"})
    assert snapshot["warnings"] == [{"section": "database_backend_activity",
                                     "error": {"kind": "DivisionByZero", "sqlstate": "22012"}}]
    assert snapshot["database_backend_activity"] == {"status": "unavailable"}
    assert snapshot["lock_waits"]["locks"] >= 1
    assert [row["status"] for row in snapshot["approved_explain"]] == ["collected"]
