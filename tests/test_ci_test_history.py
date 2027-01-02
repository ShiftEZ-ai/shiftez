"""CI test history merges preserve PostgreSQL flags across partial, sliced, unit-only and failed runs."""
import json
from types import SimpleNamespace

import pytest

from scripts import ci_test_history


def merge_file(tmp_path, rows, record, *, signature="same", name="tests/test_a.py"):
    """Merge (test, seconds, layer, failed) timing rows for one file and validate round-trip load."""
    records_dir = tmp_path / "records"
    records_dir.mkdir(exist_ok=True)
    (records_dir / "1.jsonl").write_text(
        "\n".join(json.dumps(["time", name, *row, True]) for row in rows),
        encoding="utf-8",
    )
    old = {"files": {name: record} if record is not None else {}, "sources": {}}
    merged = ci_test_history.merge(old, records_dir, lambda path: signature, lambda path: True)
    cache = tmp_path / "history.json"
    cache.write_text(json.dumps(merged), encoding="utf-8")
    assert ci_test_history.load(cache) == merged
    return merged["files"][name]


def test_partial_split_shard_preserves_postgres_on_unchanged_file(tmp_path):
    old = {
        "seconds": 6.0,
        "items": {"test_sqlite": 2.0, "test_pg": 4.0},
        "signature": "same",
        "postgres": True,
        "web": False,
    }
    # Only the non-PG shard reported; the PG item was on another shard that failed or did not upload.
    merged = merge_file(tmp_path, [["test_sqlite", 2.0, "", False]], old, signature="same")
    assert merged["postgres"] is True
    assert set(merged["items"]) == {"test_sqlite", "test_pg"}


def test_sliced_parametrized_partial_report_preserves_postgres_across_consecutive_runs(tmp_path):
    old = {
        "seconds": 6.0,
        "items": {"test_both": 6.0},
        "cases": {"test_both": 2},
        "signature": "same",
        "postgres": True,
        "web": False,
    }
    # Slice 1/2 ([h]) reported cleanly while slice 2/2 ([pg]) never reported.
    first = merge_file(tmp_path, [["test_both", 3.0, "", False]], old, signature="same")
    assert first["postgres"] is True
    assert first["cases"] == {"test_both": 2}
    # A second consecutive partial report still sees the preserved case count and never poisons postgres=False.
    second = merge_file(tmp_path, [["test_both", 3.0, "", False]], first, signature="same")
    assert second["postgres"] is True
    assert second["cases"] == {"test_both": 2}


def test_unit_only_report_preserves_postgres_on_unchanged_file(tmp_path):
    old = {
        "seconds": 5.0,
        "unit": 1.0,
        "items": {"test_unit_only": 1.0},
        "signature": "same",
        "postgres": True,
        "web": False,
    }
    merged = merge_file(tmp_path, [["test_unit_only", 1.0, "unit", False]], old, signature="same")
    assert merged["postgres"] is True


@pytest.mark.parametrize("signature", ["same", "edited"])
def test_failed_report_preserves_postgres(tmp_path, signature):
    old = {
        "seconds": 10.0,
        "items": {"test_a": 4.0, "test_b": 6.0},
        "signature": "same",
        "postgres": True,
        "web": False,
    }
    rows = [["test_a", 1.0, "", True], ["test_b", 6.0, "", False]]
    merged = merge_file(tmp_path, rows, old, signature=signature)
    assert merged["postgres"] is True


def test_empty_earlier_items_preserves_postgres_on_unchanged_file(tmp_path):
    old = {"seconds": 10.0, "items": {}, "signature": "same", "postgres": True, "web": False}
    merged = merge_file(tmp_path, [["test_sqlite", 2.0, "", False]], old, signature="same")
    assert merged["postgres"] is True


def test_edited_file_or_complete_clean_run_clears_postgres(tmp_path):
    old = {
        "seconds": 6.0,
        "items": {"test_a": 2.0, "test_b": 4.0},
        "cases": {"test_b": 2},
        "signature": "same",
        "postgres": True,
        "web": False,
    }
    # Editing the file (new signature) and passing cleanly without PG clears postgres.
    edited = merge_file(tmp_path, [["test_a", 2.0, "", False]], old, signature="edited")
    assert edited["postgres"] is False
    assert edited["cases"] == {}

    # Unchanged file where every earlier item and case ran cleanly (non-unit, zero failures) with zero PG clears postgres.
    rows = [["test_a", 2.0, "", False], ["test_b", 2.0, "", False], ["test_b", 2.0, "", False]]
    complete = merge_file(tmp_path, rows, old, signature="same")
    assert complete["postgres"] is False


def test_logreport_classifies_postgres_with_integration_or_setup_failure(tmp_path, monkeypatch):
    recorder = ci_test_history.Recorder(tmp_path)
    monkeypatch.setattr(ci_test_history, "recorder", recorder)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    try:
        reports = [
            # Parametrized PG test whose param id happens to be "unit", marked integration by conftest.
            SimpleNamespace(
                nodeid="tests/test_pg.py::test_case[unit]",
                keywords={"postgres": 1, "integration": 1, "unit": 1},
                duration=0.5,
                failed=False,
                when="call",
            ),
            # Parametrized PG test failing during setup before entering test body.
            SimpleNamespace(
                nodeid="tests/test_pg.py::test_param[pg]",
                keywords={"postgres": 1},
                duration=0.1,
                failed=True,
                when="setup",
            ),
            # Pure unit test whose param id happens to be "postgres" (no integration marker).
            SimpleNamespace(
                nodeid="tests/test_unit.py::test_cfg[postgres]",
                keywords={"unit": 1, "postgres": 1},
                duration=0.05,
                failed=False,
                when="call",
            ),
        ]
        for report in reports:
            ci_test_history.pytest_runtest_logreport(report)
    finally:
        recorder.stop()
    rows = [
        json.loads(line)
        for file in sorted(tmp_path.glob("*.jsonl"))
        for line in file.read_text(encoding="utf-8").splitlines()
    ]
    assert [(row[1], row[2], row[4], row[5], row[6]) for row in rows] == [
        ("tests/test_pg.py", "test_case", "postgres", False, False),
        ("tests/test_pg.py", "test_param", "postgres", True, True),
        ("tests/test_unit.py", "test_cfg", "unit", False, False),
    ]


@pytest.mark.parametrize("row", [[["tests/test_a.py"], "apps/a.py"], *(["tests/test_a.py", *rest] for rest in (
    [], ["apps/a.py", "apps/b.py"], [None], [7], [["apps/a.py"]], [""], ["README.md"], ["/etc/passwd"], ["../apps/a.py"],
    ["apps/../../a.py"], ["apps/./a.py"], ["apps//a.py"], ["apps/"], ["apps\\..\\a.py"]))])
def test_a_use_that_names_no_repository_file_is_dropped_and_the_others_stay(tmp_path, row):
    rows = [["use", *row], ["use", "tests/test_a.py", "apps/good.py"], ["time", "tests/test_a.py", "test_a", 1.0, "", False, True]]
    (tmp_path / "1.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    merged = ci_test_history.merge(ci_test_history.empty(), tmp_path, lambda path: "same", lambda path: True)
    assert merged["sources"] == {"apps/good.py": ["tests/test_a.py"]}
    assert merged["files"]["tests/test_a.py"]["seconds"] == 1.0


def test_format_seed_is_sorted_compact_and_round_trips(tmp_path):
    history = {
        "files": {
            "tests/test_small.py": {
                "seconds": 12.5,
                "unit": 2.0,
                "postgres": False,
                "web": False,
                "signature": "abc",
                "items": {"test_a": 12.5},
                "cases": {"test_a": 1},
            },
            "tests/test_big.py": {
                "seconds": 95.0,
                "unit": 0.0,
                "postgres": True,
                "web": True,
                "signature": "def",
                "items": {"test_z": 50.0, "test_a": 45.0},
                "cases": {"test_z": 4, "test_a": 1},
            },
        },
        "sources": {"apps/api/main.py": ["tests/test_big.py"]},
    }
    text = ci_test_history.format_seed(history, item_threshold=60.0)
    raw = json.loads(text)
    assert list(raw["files"]) == ["tests/test_big.py", "tests/test_small.py"]
    assert "items" not in raw["files"]["tests/test_small.py"]
    assert raw["files"]["tests/test_small.py"] == {"seconds": 12.5, "unit": 2.0}
    assert raw["files"]["tests/test_big.py"] == {
        "cases": {"test_a": 1, "test_z": 4},
        "items": {"test_a": 45.0, "test_z": 50.0},
        "postgres": True,
        "seconds": 95.0,
        "web": True,
    }
    seed_path = tmp_path / "seed.json"
    seed_path.write_text(text, encoding="utf-8")
    loaded = ci_test_history.load(seed_path)
    assert loaded["files"]["tests/test_big.py"]["postgres"] is True
    assert loaded["files"]["tests/test_big.py"]["cases"] == {"test_a": 1, "test_z": 4}
    assert loaded["files"]["tests/test_small.py"]["unit"] == 2.0
