"""Merge scheduled quality JUnit records and render a compact drift report."""
from __future__ import annotations
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
import xml.etree.ElementTree as ET


def _number(value):
    try: return float(value)
    except (TypeError, ValueError): return 0.0


def read_xml(path):
    root = ET.parse(path).getroot(); rows = {}
    for case in root.iter("testcase"):
        classname, name = case.attrib.get("classname", ""), case.attrib.get("name", "")
        key = f"{classname}::{name}" if classname else name
        status = "failed" if case.find("failure") is not None or case.find("error") is not None else "skipped" if case.find("skipped") is not None else "passed"
        properties = {prop.attrib.get("name", ""): prop.attrib.get("value", "") for prop in case.findall("./properties/property")}
        rows[key] = {"duration": round(_number(case.attrib.get("time")), 4), "status": status, "properties": properties}
    return rows


def load_history(path):
    try:
        runs = json.loads(path.read_text(encoding="utf-8")).get("runs", [])
        return runs if isinstance(runs, list) else []
    except (OSError, ValueError, TypeError): return []


def merge(history, records, *, lane="daily", now=None):
    return [*history, {"at": now or datetime.now(timezone.utc).isoformat(), "lane": lane, "tests": records}][-30:]


def report(history, current, *, lane="daily"):
    previous = [run for run in history[:-1] if run.get("lane", "daily") == lane]
    baselines = {}
    for run in previous:
        for key, row in run.get("tests", {}).items():
            if row.get("status") == "passed": baselines.setdefault(key, []).append(_number(row.get("duration")))
    slower, failed = [], []
    for key, row in current.items():
        if row.get("status") == "failed": failed.append(key)
        samples = baselines.get(key, [])
        if samples and row.get("status") == "passed":
            baseline = median(samples)
            if baseline > 0 and row["duration"] > baseline * 1.5 and row["duration"] - baseline > 0.5:
                slower.append((key, row["duration"], baseline))
    missing = sorted(set(baselines) - set(current))
    lines = [f"### Scheduled quality results ({lane})", "", "Timing drift is advisory and does not gate merges.", "", "| Test | Duration (s) | Recent median (s) |", "| --- | ---: | ---: |"]
    lines += [f"| `{key}` | {duration:.2f} | {baseline:.2f} |" for key, duration, baseline in sorted(slower)] or ["| _No slower tests_ |  |  |"]
    lines += ["", f"Failed tests: **{len(failed)}**", "", *[f"- `{key}`" for key in sorted(failed)], "", f"Missing tests compared with recent {lane} history: **{len(missing)}**", "", *[f"- `{key}`" for key in missing]]
    return "\n".join(lines), failed


def main():
    parser = argparse.ArgumentParser(); parser.add_argument("--records", type=Path, required=True); parser.add_argument("--history", type=Path, required=True); parser.add_argument("--json", type=Path, required=True); parser.add_argument("--summary", type=Path, required=True); parser.add_argument("--lane", choices=("daily", "weekly", "proof"), default="daily"); options = parser.parse_args()
    records = {}
    for path in sorted(options.records.rglob("*.xml")): records.update(read_xml(path))
    runs = merge(load_history(options.history), records, lane=options.lane); options.json.parent.mkdir(parents=True, exist_ok=True); options.json.write_text(json.dumps({"runs": runs}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary, failed = report(runs, records, lane=options.lane); options.summary.write_text(summary + "\n", encoding="utf-8"); print(summary); return 0 if not failed else 1


if __name__ == "__main__": raise SystemExit(main())
