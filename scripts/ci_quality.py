"""Duration-balanced, serial selection for the scheduled quality lane."""
from __future__ import annotations

import os
from pathlib import Path
from scripts import ci_test_history


def _duration(item, history):
    path, _, name = item.nodeid.partition("::")
    record = history.get("files", {}).get(path, {})
    value = record.get("items", {}).get(name.split("[", 1)[0])
    return float(value if value is not None else record.get("seconds", 5.0) / max(len(history.get("files", {})), 1))


def select_items(items, shard, total, lane, history):
    eligible = [item for item in items if lane == "weekly" or not item.nodeid.endswith("test_scale_department[stress]")]
    loads = [0.0] * total
    assignments = {}
    selected = []
    for item in sorted(eligible, key=lambda item: (-_duration(item, history), item.nodeid)):
        target = min(range(total), key=lambda number: (loads[number], number))
        loads[target] += _duration(item, history)
        assignments[item.nodeid] = target + 1
        if target + 1 == shard:
            selected.append(item)
    return selected, assignments, loads


def pytest_collection_modifyitems(config, items):
    try:
        shard = int(os.environ.get("QUALITY_SHARD", "1"))
        total = int(os.environ.get("QUALITY_SHARDS", "1"))
    except ValueError as error:
        raise RuntimeError("QUALITY_SHARD and QUALITY_SHARDS must be integers") from error
    if not 1 <= shard <= total:
        raise RuntimeError("QUALITY_SHARD must be between 1 and QUALITY_SHARDS")
    lane = os.environ.get("QUALITY_LANE", "daily")
    history = ci_test_history.load(Path(__file__).with_name("ci_test_durations.json"))
    selected, assignments, loads = select_items(items, shard, total, lane, history)
    deselected = [item for item in items if item not in selected]
    config.hook.pytest_deselected(items=deselected)
    items[:] = selected
    if shard == 1:
        print("quality shard loads:", ", ".join(f"{load:.1f}s" for load in loads))
        os.environ["QUALITY_ASSIGNMENTS"] = str(len(assignments))
