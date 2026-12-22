"""Shard and record the scheduled CPU and wall-clock quality lane.

The lane is deliberately serial. Each runner owns one deterministic slice and
pytest's JUnit output is consumed by ``ci_quality_history.py``.
"""
from __future__ import annotations

import hashlib
import os


def pytest_collection_modifyitems(config, items):
    try:
        shard = int(os.environ.get("QUALITY_SHARD", "1"))
        total = int(os.environ.get("QUALITY_SHARDS", "1"))
    except ValueError:
        raise RuntimeError("QUALITY_SHARD and QUALITY_SHARDS must be integers")
    if not 1 <= shard <= total:
        raise RuntimeError("QUALITY_SHARD must be between 1 and QUALITY_SHARDS")
    lane = os.environ.get("QUALITY_LANE", "daily")
    selected = []
    deselected = []
    for item in items:
        # The department case is useful every day. The 480-person stress case
        # is reserved for the weekly lane so daily runs remain bounded.
        if lane != "weekly" and item.nodeid.endswith("test_scale_department[stress]"):
            deselected.append(item)
            continue
        digest = hashlib.sha256(item.nodeid.encode("utf-8")).digest()
        if int.from_bytes(digest[:8], "big") % total == shard - 1:
            selected.append(item)
        else:
            deselected.append(item)
    config.hook.pytest_deselected(items=deselected)
    items[:] = selected
