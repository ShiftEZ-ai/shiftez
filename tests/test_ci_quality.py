from types import SimpleNamespace
from scripts.ci_quality import select_items
from scripts.ci_quality_history import merge, report


def test_quality_selection_balances_and_keeps_stress_weekly():
    items = [SimpleNamespace(nodeid=nodeid) for nodeid in ("tests/test_fast.py::test_fast", "tests/test_slow.py::test_slow", "tests/test_golden_department.py::test_scale_department[department]", "tests/test_golden_department.py::test_scale_department[stress]")]
    history = {"files": {"tests/test_slow.py": {"seconds": 20}, "tests/test_fast.py": {"seconds": 1}, "tests/test_golden_department.py": {"seconds": 10}}}
    assert all("[stress]" not in item.nodeid for item in select_items(items, 1, 2, "daily", history)[0])
    assert sum(len(select_items(items, shard, 2, "weekly", history)[0]) for shard in (1, 2)) == len(items)


def test_history_medians_and_missing_are_lane_specific():
    old = merge([], {"a": {"duration": 1, "status": "passed", "properties": {}}}, lane="daily", now="1")
    old = merge(old, {"b": {"duration": 2, "status": "passed", "properties": {}}}, lane="weekly", now="2")
    current = {"a": {"duration": 3, "status": "passed", "properties": {}}}
    summary, failed = report(merge(old, current, lane="daily", now="3"), current, lane="daily")
    assert not failed and "3.00" in summary and "weekly history" not in summary
