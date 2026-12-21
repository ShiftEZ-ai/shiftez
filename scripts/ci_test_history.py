"""Record how long tests take and which repository files they use, and merge those records between main runs.

As a pytest plugin (-p scripts.ci_test_history) this appends JSON lines to CI_HISTORY_DIR. Each process writes its own
file straight away, because the browser tests' API server is a forked process that is stopped without cleanup.
"""
import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SEED = ROOT / "scripts/ci_test_durations.json"
PREFIX = str(ROOT) + os.sep
SOURCES = ("apps/", "packages/", "scripts/", "migrations/", "tests/", "infra/", "requirements/")
WEB_BUILD = "apps/web/dist/"


def empty():
    return {"files": {}, "sources": {}}


def load(*paths):
    """Later files replace earlier records. A missing or damaged cache only means less history."""
    history = empty()
    for path in paths:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            files, sources = dict(data["files"]), dict(data.get("sources", {}))
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"No usable test history in {path}: {type(error).__name__}", file=sys.stderr)
            continue
        history["files"].update(files)
        history["sources"] = sources or history["sources"]
    return history


class Recorder:
    def __init__(self, directory):
        self.directory, self.test, self.seen, self.output, self.pid = Path(directory), None, set(), None, None
        self.directory.mkdir(parents=True, exist_ok=True)

    def write(self, *row):
        if self.pid != os.getpid():
            self.pid = os.getpid()
            self.output = os.open(self.directory / f"{os.environ.get('CI_SHARD', 'local')}-{self.pid}.jsonl",
                                  os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        os.write(self.output, (json.dumps(row) + "\n").encode())

    def start(self):
        """Watch calls and file opens. The callbacks use only local names: they can still fire at interpreter exit."""
        monitoring, prefix, sources, separator = sys.monitoring, PREFIX, SOURCES, os.sep
        disable, fspath, absolute, path_types = monitoring.DISABLE, os.fspath, os.path.abspath, (str, os.PathLike)

        def use(path):
            if self.test is None or not path.startswith(prefix):
                return
            name = path[len(prefix):].replace(separator, "/")
            if name.startswith(sources) and name != self.test and name not in self.seen:
                self.seen.add(name)
                self.write("use", self.test, name)

        def called(code, _offset):
            if code.co_flags & 0x1:  # Function code; module and class bodies run once, for whichever test imports first.
                use(code.co_filename)
            return disable  # Once per function and test file keeps this almost free.

        def audited(event, arguments):
            if event == "open" and self.test is not None and isinstance(arguments[0], path_types):
                path = fspath(arguments[0])
                # Importing opens Python sources too; calls into them are recorded above instead.
                if isinstance(path, str) and not path.endswith((".py", ".pyc")):
                    use(absolute(path))

        self.tool = next(tool for tool in (3, 4) if monitoring.get_tool(tool) is None)
        monitoring.use_tool_id(self.tool, "ci-test-history")
        monitoring.register_callback(self.tool, monitoring.events.PY_START, called)
        monitoring.set_events(self.tool, monitoring.events.PY_START)
        sys.addaudithook(audited)  # Audit hooks cannot be removed; stop() leaves this one idle.

    def stop(self):
        self.test = None
        if getattr(self, "tool", None) is not None:
            sys.monitoring.set_events(self.tool, 0)
            sys.monitoring.free_tool_id(self.tool)
            self.tool = None

    def enter(self, test):
        if test != self.test:
            self.test, self.seen = test, set()
            sys.monitoring.restart_events()


recorder = None


def pytest_configure(config):
    global recorder
    if os.environ.get("CI_HISTORY_DIR"):
        recorder = Recorder(os.environ["CI_HISTORY_DIR"])
        if hasattr(config, "workerinput") or not getattr(config.option, "numprocesses", None):
            recorder.start()


def pytest_unconfigure(config):
    if recorder:
        recorder.stop()


def pytest_runtest_logstart(nodeid):
    # The xdist controller also reports starts, but only processes that run tests record what they use.
    if recorder:
        recorder.enter(nodeid.partition("::")[0])


def pytest_runtest_logreport(report):
    # An xdist worker forwards its reports to the controller, which would otherwise count them twice.
    if recorder and "PYTEST_XDIST_WORKER" not in os.environ:
        path, _, name = report.nodeid.partition("::")
        layer = "unit" if "unit" in report.keywords else "postgres" if "postgres" in report.keywords else ""
        recorder.write("time", path, re.split(r"\[|::", name)[0], round(report.duration, 4), layer, report.failed,
                       report.when == "setup")


def web_source(name):
    """The repository file behind a built web asset, so a web change selects the browser tests that load it."""
    asset = re.sub(r"^assets/[0-9a-f]{64}/", "", name.removeprefix(WEB_BUILD)).removesuffix(".gz")
    for candidate in (f"apps/web/src/{asset.removesuffix('.js')}.ts", f"apps/web/public/assets/{asset}",
                      f"apps/web/public/{asset}"):
        if (ROOT / candidate).is_file():
            return candidate
    return None


def merge(history, directory, signature, exists=lambda path: (ROOT / path).is_file()):
    """Fold a run's records into the history. Tests that did not run keep their earlier records."""
    times, layers, uses = defaultdict(lambda: defaultdict(float)), defaultdict(lambda: defaultdict(float)), defaultdict(set)
    failed, cases = set(), defaultdict(lambda: defaultdict(int))
    for record in sorted(Path(directory).rglob("*.jsonl")):
        for line in record.read_text(encoding="utf-8").splitlines():
            try:
                kind, path, *rest = json.loads(line)
            except ValueError:
                continue  # A killed server process can leave half a line.
            if kind == "use":
                uses[path].add(rest[0])
            else:
                name, seconds, layer, failure, started = rest
                cases[path][name] += started
                times[path][name] += seconds
                layers[path][layer] += seconds
                if failure:
                    failed.add(path)
    files = {path: record for path, record in history["files"].items() if exists(path)}
    for path in sorted(set(times)):
        if not exists(path):
            continue
        current, record = signature(path), files.get(path, {})
        # An edited file may have lost tests; an unchanged one may be missing a shard that never reported.
        items = dict(record.get("items", {})) if record.get("signature") == current else {}
        items.update((name, round(value, 2)) for name, value in times[path].items())
        files[path] = {
            "seconds": round(sum(items.values()), 2), "unit": round(layers[path]["unit"], 2), "items": items,
            "cases": {name: count for name, count in cases[path].items() if count > 1},
            "signature": current, "postgres": "postgres" in layers[path],
            # A failure may mean the web build was missing, so the next run provides it.
            "web": path in failed or any(name.startswith(WEB_BUILD) for name in uses[path]),
        }
    sources = defaultdict(set)
    for source, tests in history["sources"].items():
        sources[source].update(test for test in tests if test not in times and exists(test))
    for path in times:
        for name in uses[path]:
            source = web_source(name) if name.startswith(WEB_BUILD) else name
            if source and exists(path):
                sources[source].add(path)
    return {"files": files, "sources": {source: sorted(tests) for source, tests in sorted(sources.items()) if tests}}


if __name__ == "__main__":
    from scripts.ci_select_tests import Repository

    parser = argparse.ArgumentParser(description="Merge the records of a main run into the cached history.")
    parser.add_argument("--records", type=Path, required=True)
    parser.add_argument("--history", type=Path, required=True)
    options = parser.parse_args()
    merged = merge(load(SEED, options.history), options.records, Repository().signature)
    options.history.parent.mkdir(parents=True, exist_ok=True)
    options.history.write_text(json.dumps(merged, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    print(f"Recorded {len(merged['files'])} test files and {len(merged['sources'])} source files")
