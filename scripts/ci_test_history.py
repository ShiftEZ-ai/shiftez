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
SEED_ITEM_THRESHOLD = 60.0  # Keep per-item/case timings in the committed seed for files long enough to split.
PREFIX = str(ROOT) + os.sep
SOURCES = ("apps/", "packages/", "scripts/", "migrations/", "tests/", "infra/", "requirements/")
WEB_BUILD = "apps/web/dist/"
# Python writes bytecode under a new temporary name each time (x.cpython-313.pyc.139738167244720), so these entries only
# ever pile up. No change to a repository file can match one.
CACHE_FILE = re.compile(r"(^|/)(__pycache__|\.[^/]*_cache)/|\.py[co](\.\d+)?$")


# One run counts at most this many times a test's earlier duration, so averaging raises it by half at most. A test that
# really became slower gets there over the next runs.
MAX_UPWARD_FACTOR = 2.0
# Below this, a duration counts as this long when capped: such noise unbalances no shard, and rounding cannot hold it back.
MIN_CAPPED_SECONDS = 1.0


def empty():
    return {"files": {}, "sources": {}}


def seconds(value):
    """Whether this is a usable duration. NaN fails the comparison, and the limit keeps every sum finite."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e9


def clean(record):
    """A file record with only well-formed fields, or None. Planning trusts every field it reads."""
    if not isinstance(record, dict) or not seconds(record.get("seconds")):
        return None
    kept = {"seconds": record["seconds"]}
    if seconds(record.get("unit")):
        kept["unit"] = record["unit"]
    kept.update((key, record[key]) for key in ("postgres", "web") if isinstance(record.get(key), bool))
    if isinstance(record.get("signature"), str):
        kept["signature"] = record["signature"]
    for key, valid in (("items", seconds), ("cases", lambda count: seconds(count) and isinstance(count, int))):
        if isinstance(record.get(key), dict):
            kept[key] = {name: value for name, value in record[key].items() if isinstance(name, str) and valid(value)}
    return kept


def load(*paths):
    """Later files replace earlier records. A missing or damaged cache, or damaged entries, only mean less history."""
    history = empty()
    for path in paths:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            files, sources = dict(data["files"]), dict(data.get("sources", {}))
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"No usable test history in {path}: {type(error).__name__}", file=sys.stderr)
            continue
        records = {name: record for name, record in ((name, clean(record)) for name, record in files.items())
                   if isinstance(name, str) and record is not None}
        if len(records) < len(files):
            print(f"Ignored {len(files) - len(records)} damaged test records in {path}", file=sys.stderr)
        history["files"].update(records)
        sources = {name: [test for test in tests if isinstance(test, str)] for name, tests in sources.items()
                   if isinstance(name, str) and isinstance(tests, list)}
        history["sources"] = sources or history["sources"]
    return history


class Recorder:
    """Records for one process. Recording is a best effort: any failure turns it off with one warning, never a test
    failure. Its hooks use only attributes, because they can still fire while the interpreter exits."""

    def __init__(self, directory):
        self.test, self.seen, self.output, self.pid = None, set(), None, None
        self.tool, self.monitoring, self.disable_event, self.active, self.warned = None, None, None, False, False
        self.open, self.write_bytes, self.getpid, self.dumps = os.open, os.write, os.getpid, json.dumps
        self.fspath, self.absolute, self.path_types = os.fspath, os.path.abspath, (str, os.PathLike)
        self.prefix, self.sources, self.separator, self.stderr = PREFIX, SOURCES, os.sep, sys.stderr
        self.cache_file = CACHE_FILE.search
        self.flags, self.shard = os.O_WRONLY | os.O_CREAT | os.O_APPEND, os.environ.get("CI_SHARD", "local")
        try:
            self.directory = Path(directory)
            self.directory.mkdir(parents=True, exist_ok=True)
            self.active = True
        except Exception as error:
            self.fail(error)

    def fail(self, error):
        self.active, self.test = False, None
        try:
            if self.tool is not None:
                self.monitoring.set_events(self.tool, 0)
        except Exception:
            pass
        if not self.warned:
            self.warned = True
            try:
                print(f"Test history recording is off: {type(error).__name__}: {error}", file=self.stderr, flush=True)
            except Exception:
                pass

    def write(self, *row):
        if not self.active:
            return
        try:
            pid = self.getpid()
            if self.pid != pid:
                self.output = self.open(str(self.directory / f"{self.shard}-{pid}.jsonl"), self.flags, 0o644)
                self.pid = pid
            self.write_bytes(self.output, (self.dumps(row) + "\n").encode())
        except Exception as error:
            self.fail(error)

    def use(self, path):
        if self.test is None or not path.startswith(self.prefix):
            return
        name = path[len(self.prefix):].replace(self.separator, "/")
        if name.startswith(self.sources) and name != self.test and name not in self.seen and not self.cache_file(name):
            self.seen.add(name)
            self.write("use", self.test, name)

    def called(self, code, _offset):
        try:
            if self.active and code.co_flags & 0x1:  # Function code; module and class bodies run once, at first import.
                self.use(code.co_filename)
        except Exception as error:
            self.fail(error)
        return self.disable_event  # Once per function and test file keeps this almost free.

    def audited(self, event, arguments):
        if event != "open" or self.test is None:
            return
        try:
            if isinstance(arguments[0], self.path_types):
                path = self.fspath(arguments[0])
                # Importing opens Python sources too; calls into them are recorded above instead.
                if isinstance(path, str) and not path.endswith((".py", ".pyc")):
                    self.use(self.absolute(path))
        except Exception as error:
            self.fail(error)

    def start(self):
        """Watch function calls and file opens."""
        if not self.active:
            return
        try:
            monitoring = self.monitoring = sys.monitoring
            self.disable_event = monitoring.DISABLE
            tool = next((tool for tool in (3, 4) if monitoring.get_tool(tool) is None), None)
            if tool is None:
                raise RuntimeError("sys.monitoring tools 3 and 4 are both in use")
            monitoring.use_tool_id(tool, "ci-test-history")
            self.tool = tool
            monitoring.register_callback(tool, monitoring.events.PY_START, self.called)
            monitoring.set_events(tool, monitoring.events.PY_START)
            sys.addaudithook(self.audited)  # Audit hooks cannot be removed; stop() leaves this one idle.
        except Exception as error:
            self.fail(error)

    def stop(self):
        self.test = None
        try:
            if self.tool is not None:
                self.monitoring.set_events(self.tool, 0)
                self.monitoring.free_tool_id(self.tool)
                self.tool = None
        except Exception:
            pass

    def enter(self, test):
        if not self.active or test == self.test:
            return
        try:
            self.test, self.seen = test, set()
            if self.tool is not None:
                self.monitoring.restart_events()
        except Exception as error:
            self.fail(error)


recorder = None


def pytest_configure(config):
    global recorder
    if os.environ.get("CI_HISTORY_DIR"):
        recorder = Recorder(os.environ["CI_HISTORY_DIR"])
        try:
            if hasattr(config, "workerinput") or not getattr(config.option, "numprocesses", None):
                recorder.start()
        except Exception as error:
            recorder.fail(error)


def pytest_unconfigure(config):
    if recorder:
        recorder.stop()


def pytest_runtest_logstart(nodeid):
    # The xdist controller also reports starts, but only processes that run tests record what they use.
    if recorder:
        recorder.enter(nodeid.partition("::")[0])


def pytest_runtest_logreport(report):
    # An xdist worker forwards its reports to the controller, which would otherwise count them twice.
    if not recorder or not recorder.active or "PYTEST_XDIST_WORKER" in os.environ:
        return
    try:
        path, _, name = report.nodeid.partition("::")
        if "postgres" in report.keywords and ("integration" in report.keywords or "unit" not in report.keywords):
            layer = "postgres"
        elif "unit" in report.keywords:
            layer = "unit"
        else:
            layer = ""
        recorder.write("time", path, re.split(r"\[|::", name)[0], round(report.duration, 4), layer, report.failed,
                       report.when == "setup")
    except Exception as error:
        recorder.fail(error)


def web_source(name):
    """The repository file behind a built web asset, so a web change selects the browser tests that load it."""
    asset = re.sub(r"^assets/[0-9a-f]{64}/", "", name.removeprefix(WEB_BUILD)).removesuffix(".gz").removesuffix(".br")
    asset = re.sub(r"-[0-9A-Z]{8}\.js$", ".js", asset)  # The bundler's name for the file behind an import().
    for candidate in (f"apps/web/src/{asset.removesuffix('.js')}.ts", f"apps/web/public/assets/{asset}",
                      f"apps/web/public/{asset}"):
        if (ROOT / candidate).is_file():
            return candidate
    return None


def rounded(value):
    """To two decimals, but a test that takes any time never becomes free."""
    return max(round(value, 2), 0.01) if value > 0 else 0.0


def smoothed(value, earlier):
    """A new measurement averaged with the earlier duration. A test without one keeps its full measurement."""
    if earlier is None:
        return rounded(value)
    return rounded((min(value, MAX_UPWARD_FACTOR * max(earlier, MIN_CAPPED_SECONDS)) + earlier) / 2)


def names_source(path, rest):
    """Whether a use row names one test file and one file inside the repository, as Recorder.use() writes it."""
    return (isinstance(path, str) and len(rest) == 1 and isinstance(rest[0], str) and rest[0].startswith(SOURCES)
            and "\\" not in rest[0] and not {"", ".", ".."} & set(rest[0].split("/")))


def merge(history, directory, signature, exists=lambda path: (ROOT / path).is_file()):
    """Fold a run's records into the history. Tests that did not run, failed or have a damaged duration keep
    their earlier one."""
    from scripts.ci_shard_tests import durations

    times, units = defaultdict(lambda: defaultdict(float)), defaultdict(lambda: defaultdict(float))
    unusable, uses, failed, postgres = defaultdict(set), defaultdict(set), set(), set()
    cases = defaultdict(lambda: defaultdict(int))
    for record in sorted(Path(directory).rglob("*.jsonl")):
        for line in record.read_text(encoding="utf-8").splitlines():
            try:
                kind, path, *rest = json.loads(line)
            except ValueError:
                continue  # A killed server process can leave half a line.
            if kind == "use":
                if names_source(path, rest):
                    uses[path].add(rest[0])
            else:
                name, duration, layer, failure, started = rest
                if failure:
                    failed.add(path)
                # The time of a failed test says when it broke or reached its time limit, not how long it takes.
                if failure or not seconds(duration):
                    unusable[path].add(name)
                    duration = 0
                cases[path][name] += started
                times[path][name] += duration
                if layer == "unit":
                    units[path][name] += duration
                elif layer == "postgres":
                    postgres.add(path)
    files = {path: record for path, record in ((path, clean(record)) for path, record in history["files"].items())
             if record is not None and exists(path)}
    expected = durations({"files": dict(files)})
    for path in sorted(times):
        if not exists(path):
            continue
        current, record, untimed = signature(path), files.get(path, {}), unusable.get(path, set())
        earlier, unchanged = record.get("items", {}), record.get("signature") == current
        earlier_cases = record.get("cases", {})
        # An edited file may have lost tests; an unchanged one may be missing a shard that never reported.
        items = {name: value for name, value in earlier.items() if unchanged or name in untimed}
        items.update((name, smoothed(value, items.get(name))) for name, value in times[path].items() if name not in untimed)
        merged_cases = {name: count for name, count in earlier_cases.items() if unchanged}
        for name, count in cases[path].items():
            if count > 1:
                merged_cases[name] = max(merged_cases.get(name, 0), count) if unchanged else count
            elif not unchanged:
                merged_cases.pop(name, None)
        merged_cases = {name: count for name, count in merged_cases.items() if count > 1}
        total = sum(items.values())
        unit = sum(items.get(name, 0) if name in untimed else value for name, value in units[path].items())
        unknown = untimed - items.keys()
        if unknown:  # Without these tests the file would look too short, or even free.
            total = max(total, expected(path))
        # A partial, split, sliced, unit-only or failed run cannot prove that a file's PostgreSQL tests disappeared.
        incomplete = (
            not earlier
            or not (earlier.keys() <= times[path].keys())
            or any(cases[path].get(name, 0) < count for name, count in earlier_cases.items())
            or (bool(units[path]) and times[path].keys() <= units[path].keys())
        )
        keep_postgres = bool(record.get("postgres")) and (path in failed or (unchanged and incomplete))
        keep_web = bool(record.get("web")) and (path in failed or (unchanged and incomplete))
        files[path] = {
            "seconds": rounded(total), "unit": rounded(unit), "items": items,
            "cases": merged_cases,
            "signature": current,
            "postgres": path in postgres or keep_postgres,
            # A failure may mean the web build was missing, so the next run provides it.
            "web": path in failed or keep_web or any(name.startswith(WEB_BUILD) for name in uses[path]),
        }
        if unknown & units[path].keys():
            if "unit" in record:
                files[path]["unit"] = max(files[path]["unit"], record["unit"])
            else:
                del files[path]["unit"]  # Planning then counts the whole file.
    sources = defaultdict(set)
    for source, tests in history["sources"].items():
        # An immediate failure can emit only its timing row, with no source rows. Keep its prior links so the
        # next selector run still has the evidence needed to exercise the affected test.
        sources[source].update(test for test in tests if (test not in times or test in failed) and exists(test))
    for path in times:
        for name in uses[path]:
            source = web_source(name) if name.startswith(WEB_BUILD) else name
            if source and exists(path):
                sources[source].add(path)
    return {"files": files, "sources": {source: sorted(tests) for source, tests in sorted(sources.items())
                                        if tests and not CACHE_FILE.search(source)}}


SKEW_TARGET = 1.35  # The longest shard's test time over the average. Reported, never enforced.


def skew_summary(directory):
    """Markdown comparing each bucket's shards, naming the longest shard and its slowest test when over target."""
    shards = defaultdict(lambda: defaultdict(float))
    for record in sorted(Path(directory).rglob("*.jsonl")):
        shard = record.stem.rpartition("-")[0]  # Recorder names files <bucket>-<shard>-<pid>.
        for line in record.read_text(encoding="utf-8").splitlines():
            try:
                kind, path, *rest = json.loads(line)
            except ValueError:
                continue  # A killed server process can leave half a line.
            if kind == "time" and seconds(rest[1]):
                shards[shard][f"{path}::{rest[0]}"] += rest[1]
    lines = ["### Shard balance by test time", "", "| Tests | Shards | Max/avg | Target | Result |", "|---|---:|---:|---:|---|"]
    for bucket in sorted({shard.rpartition("-")[0] for shard in shards}):
        totals = {shard: sum(tests.values()) for shard, tests in shards.items() if shard.rpartition("-")[0] == bucket}
        average = sum(totals.values()) / len(totals)
        if not average:
            continue
        longest = max(totals, key=totals.get)
        skew, result = totals[longest] / average, "within target"
        if skew > SKEW_TARGET:
            slowest = max(shards[longest], key=shards[longest].get)
            result = (f"**over target**: straggler {longest}, {totals[longest]:.0f}s; "
                      f"its slowest test is `{slowest}`, {shards[longest][slowest]:.0f}s")
        lines.append(f"| {bucket} | {len(totals)} | {skew:.2f}x | <= {SKEW_TARGET}x | {result} |")
    return "\n".join(lines) + "\n"


def seed_record(record, *, item_threshold=SEED_ITEM_THRESHOLD):
    """Compact one file record for the committed seed while preserving every planning field."""
    entry = {"seconds": record["seconds"]}
    if record.get("unit"):
        entry["unit"] = record["unit"]
    if record.get("postgres"):
        entry["postgres"] = True
    if record.get("web"):
        entry["web"] = True
    if record["seconds"] >= item_threshold and record.get("items"):
        entry["items"] = {name: record["items"][name] for name in sorted(record["items"])}
        if record.get("cases"):
            entry["cases"] = {name: record["cases"][name] for name in sorted(record["cases"])}
    return entry


def format_seed(history, *, item_threshold=SEED_ITEM_THRESHOLD):
    """Deterministic one-file-per-line JSON for scripts/ci_test_durations.json."""
    files = {path: seed_record(record, item_threshold=item_threshold)
             for path, record in sorted(history["files"].items())}
    lines = ['{"files":{']
    keys = list(files)
    for index, path in enumerate(keys):
        comma = "," if index < len(keys) - 1 else ""
        lines.append(f"{json.dumps(path)}:{json.dumps(files[path], separators=(',', ':'), sort_keys=True)}{comma}")
    lines.append("}}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    from scripts.ci_select_tests import Repository

    parser = argparse.ArgumentParser(description="Merge the records of a main run into the cached history.")
    parser.add_argument("--records", type=Path, required=True)
    parser.add_argument("--history", type=Path, help="Path to the merged cache history JSON.")
    parser.add_argument("--seed", type=Path, help="Write a compact committed seed JSON merged fresh from records.")
    parser.add_argument("--summary", type=Path, help="Append the shard balance to this Markdown file.")
    options = parser.parse_args()
    if not options.history and not options.seed:
        parser.error("at least one of --history or --seed is required")
    repository = Repository()
    if options.history:
        merged = merge(load(SEED, options.history), options.records, repository.signature)
        options.history.parent.mkdir(parents=True, exist_ok=True)
        options.history.write_text(json.dumps(merged, separators=(",", ":"), sort_keys=True), encoding="utf-8")
        print(f"Recorded {len(merged['files'])} test files and {len(merged['sources'])} source files")
    if options.seed:
        fresh = merge(empty(), options.records, repository.signature)
        options.seed.parent.mkdir(parents=True, exist_ok=True)
        options.seed.write_text(format_seed(fresh), encoding="utf-8")
        print(f"Wrote seed with {len(fresh['files'])} test files to {options.seed}")
    if options.summary:
        with options.summary.open("a", encoding="utf-8") as file:
            file.write(skew_summary(options.records))
