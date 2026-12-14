"""Sweep evidence shared by the runner and reader independently of the preloaded pytest plugin."""
import json
from pathlib import Path


FUNCTIONAL_EXCLUSIONS = ("quarantine", "cpu_budget", "wall_benchmark")
SWEEP_CASES_SUFFIX = ".sweep-cases.json"


class SweepCases:
    """Observe resolved parameters and inherited marks before pytest applies -m."""

    def __init__(self, output):
        self.output = Path(output)
        self.cases = []

    def pytest_itemcollected(self, item):
        reasons = sorted({mark.name for mark in item.iter_markers()} & set(FUNCTIONAL_EXCLUSIONS))
        self.cases.append([item.nodeid, reasons])

    def pytest_collection_finish(self, session):
        self.output.write_text(json.dumps(self.cases), encoding="utf-8")
