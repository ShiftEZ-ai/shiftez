import json
from pathlib import Path

import pytest


def _assert_no_removed_skips(known_skips, removed_tests):
    removed_nodes = {row["node"] for row in removed_tests["removed_nodes"]}
    removed_files = {row["file"] for row in removed_tests["removed"]}
    for skip in known_skips["skips"]:
        node = skip["node"]
        if node in removed_nodes or node.partition("::")[0] in removed_files:
            pytest.fail(f"Removed test still listed in ci/known-skips.json: {node}")


def test_known_skips_exclude_removed_tests():
    ci = Path(__file__).resolve().parents[1] / "ci"
    _assert_no_removed_skips(
        json.loads((ci / "known-skips.json").read_text(encoding="utf-8")),
        json.loads((ci / "removed-tests.json").read_text(encoding="utf-8")),
    )


@pytest.mark.parametrize("removal", ["node", "file"])
def test_removed_skip_reports_offending_node(removal):
    path = "tests/test_example.py"
    node = f"{path}::TestExample::test_value[old]"
    removed = {
        "removed_nodes": [{"node": node}] if removal == "node" else [],
        "removed": [{"file": path}] if removal == "file" else [],
    }
    with pytest.raises(pytest.fail.Exception) as error:
        _assert_no_removed_skips({"skips": [{"node": node}]}, removed)
    assert str(error.value) == f"Removed test still listed in ci/known-skips.json: {node}"
