"""Run the tests that are too slow or too variable for other CI jobs in their own lane, and record their numbers.

The shards run the speed and scale tests (cpu_budget and wall_benchmark), one at a time on each runner and never
retried. JOBS adds the load, cross-browser, every-screen, screen-walk, two-process and random-data runs. The daily lane leaves out the largest
synthetic department and the weekly jobs; the weekly lane, the first run of each week, has everything.

- plan    chooses the lane and fetches the history that the newest run on this branch left as an artifact
- plugin  (-p scripts.ci_quality) keeps one shard's tests, or all tests of the job QUALITY_JOB names, and writes a JSON
          line for each result as it happens
- tool    runs the command of a job that is not a pytest run and writes its result in the same lines
- report  compares the results with the median of recent runs of the same lane and extends the history
- alert   opens, updates or closes the lane's one issue

A later job can join the lane with a line in JOBS and by uploading the same JSON lines as quality-records-<name>.
"""
import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from statistics import median
import subprocess
import sys
import tempfile
from textwrap import dedent
import time

from scripts import machine_speed
from scripts.ci_shard_tests import pack, percentile_75

SHARDS = 8
MARKS = ("cpu_budget", "wall_benchmark")
LANES = ("daily", "weekly")
# The jobs beside the shards. A daily job is in both lanes.
JOBS = {"load-ramp": "weekly", "load-soak": "weekly", "random-data": "weekly", "screens": "daily",
        "two-api-sweeps": "weekly", "two-api-journeys": "weekly",
        "screen-walk-1": "daily", "screen-walk-2": "daily", "webkit": "daily", "firefox": "daily"}
WEEKLY_ONLY = re.compile(r"\[(?:.*-)?(?:stress|xl)(?:-.*)?\]|largest_size")  # The 480-person department.
RECENT_RUNS = 10  # A median covers at most this many runs.
KEPT_RUNS = 30  # For each lane.
SLOWER_RATIO, SLOWER_SECONDS = 1.5, 0.5  # Hosted runners differ too much from each other for less to mean anything.
SLOWER_P95_SECONDS = 0.1  # A p95 comes from many requests, so it varies less than one test's duration.
HIGHER_PEAK = 10  # MiB or connections.
TIMING = re.compile(r"(?:seconds|_ms|_s|_cpu)(?:_median)?$")  # Recorded properties that are times.
MESSAGE_LENGTH, PROPERTY_LENGTH, REPLAY_LENGTH, ISSUE_LENGTH = 400, 2000, 4000, 60_000
REPLAY = re.compile(r"Falsifying (?:explicit )?example:|Failing (?:explicit )?test case:")  # Hypothesis, before and now.
# Breaches with an open issue, by test and by the name of the limit. They still count as failed, but the report lists them
# apart, so that a new one is seen at once. Take a line out when its issue is closed.
KNOWN = {
    "tests/test_backend_reads_scale.py::test_department_person_fairness_time": {"fairness": 694},
    "tests/test_backend_scale.py::test_department_interactive_paths_time": {"preview": 4189, "add": 4189, "create": 4191},
    "tests/test_draft_edit_scale.py::test_a_50_issue_batch_and_its_undo_time": {"preview": 4190, "undo": 4190},
    "tests/test_replace_ranking.py::test_a_50_issue_replace_ranking_time": {"ranking": 4188},
    # A change of a rota that waits too long for another change of the same rota.
    "load-ramp": {"save time": 110}, "load-soak": {"save time": 110},
}
WORKFLOW = ".github/workflows/ci.yml"
HISTORY = "quality-history"
MARKER = "<!-- ci-quality-alert -->"
TITLE = "Scheduled quality tests are failing"


# Planning

def choose_lane(requested, now, runs, readable=True):
    """The requested lane, or weekly for the first run in each week. Weeks start on Sunday, in UTC.

    GitHub can start a nightly run many hours late or drop it, so the hour says nothing. The recorded weekly runs do:
    a late start past midnight neither skips the week nor repeats it. Without a readable history, Sunday decides.
    """
    if requested in LANES:
        return requested
    if not readable:
        return "weekly" if now.weekday() == 6 else "daily"
    sunday = (now - timedelta(days=(now.weekday() + 1) % 7)).date().isoformat()
    done = any(run["lane"] == "weekly" and run["at"][:10] >= sunday for run in runs)
    return "daily" if done else "weekly"


def gh(*arguments, body=None):
    return subprocess.run(["gh", *arguments], check=True, stdout=subprocess.PIPE, text=True,
                          input=None if body is None else json.dumps(body)).stdout


def fetch_history(repository, branch, call=gh):
    """The recorded runs, oldest first. A branch without any starts with none; every other fault is raised."""
    listed = json.loads(call("api", f"repos/{repository}/actions/artifacts?name={HISTORY}&per_page=100"))["artifacts"]
    # A pull request from a fork can upload any artifact, so only this repository's own branch counts.
    own = [artifact for artifact in listed if not artifact["expired"]
           and artifact["workflow_run"]["head_branch"] == branch
           and artifact["workflow_run"]["head_repository_id"] == artifact["workflow_run"]["repository_id"]]
    for artifact in sorted(own, key=lambda artifact: artifact["created_at"], reverse=True):
        number = str(artifact["workflow_run"]["id"])
        # Any workflow run on this branch can use the artifact's name. Only this lane's own runs write the history.
        run = json.loads(call("api", f"repos/{repository}/actions/runs/{number}"))
        if run["path"].partition("@")[0] != WORKFLOW or run["event"] not in ("schedule", "workflow_dispatch"):
            continue
        with tempfile.TemporaryDirectory() as directory:
            call("run", "download", number, "--repo", repository, "--name", HISTORY, "--dir", directory)
            return json.loads((Path(directory) / "history.json").read_text(encoding="utf-8"))["runs"]
    return []


def plan(requested, repository, branch, now, call=gh):
    """The lane and its history. An unreadable history does not stop the tests, but the report shows it as a fault."""
    planned = {"at": now.isoformat(), "runs": [], "problem": None}
    try:
        planned["runs"] = fetch_history(repository, branch, call)
    except Exception as error:
        planned["problem"] = f"The history could not be read: {type(error).__name__}"
        print(f"::error::{planned['problem']}: {error}")
    planned["lane"] = choose_lane(requested, now, planned["runs"], readable=not planned["problem"])
    return planned


def known_seconds(runs):
    """The median recent duration of each test, from both lanes."""
    samples = defaultdict(list)
    for run in reversed(runs):
        for test, row in run["tests"].items():
            if len(samples[test]) < RECENT_RUNS:
                samples[test].append(row["seconds"])
    return {test: median(values) for test, values in samples.items()}


def assign(tests, runs):
    """The shard number of each test. A file stays whole, because its tests often share one costly measurement."""
    known = known_seconds(runs)
    default = percentile_75([known[test] for test in tests if test in known])
    files = defaultdict(list)
    for test in tests:
        files[test.partition("::")[0]].append(test)
    units = [{"args": [path], "seconds": sum(known.get(test, default) for test in found)}
             for path, found in files.items()]
    return {test: number for number, shard in enumerate(pack(units, SHARDS), 1)
            for unit in shard for test in files[unit["args"][0]]}


# The pytest plugin

def source():
    """The name of the job that writes these records, or the number of the shard."""
    return os.environ.get("QUALITY_JOB") or int(os.environ["SHARD"])


def named(test):
    """A job's tests carry its name, because two jobs can run the same test."""
    return f"{source()}: {test}" if os.environ.get("QUALITY_JOB") else test


def write(**row):
    path = Path(os.environ["QUALITY_RECORDS"]) / f"tests-{source()}{os.environ.get('PYTEST_XDIST_WORKER', '')}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(row, default=str) + "\n")


def pytest_collection_modifyitems(config, items):
    if os.environ.get("QUALITY_JOB"):
        return
    planned = json.loads(Path(os.environ["QUALITY_PLAN"]).read_text(encoding="utf-8"))
    due = [item for item in items if any(map(item.get_closest_marker, MARKS))
           and (planned["lane"] == "weekly" or not WEEKLY_ONLY.search(item.nodeid))]
    shard = assign([item.nodeid for item in due], planned["runs"])
    # Each shard lists the whole lane, so the report also misses the tests of a shard that never started.
    write(planned=sorted(shard))
    keep = {test for test, number in shard.items() if number == int(os.environ["SHARD"])}
    config.hook.pytest_deselected(items=[item for item in items if item.nodeid not in keep])
    # Playwright leaves an event loop running, in which other tests cannot start their own, so browser tests go last.
    items[:] = sorted((item for item in items if item.nodeid in keep),
                      key=lambda item: item.get_closest_marker("browser") is not None)


def pytest_collection_finish(session):
    """A job plans what -k or -m left it, because another job can run the rest of the same file."""
    if os.environ.get("QUALITY_JOB") and os.environ.get("PYTEST_XDIST_WORKER", "gw0") == "gw0":  # Each worker collects the same.
        write(planned=sorted(named(item.nodeid) for item in session.items))


def failure_message(report):
    crash = getattr(report.longrepr, "reprcrash", None)
    text = crash.message if crash else report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
    text, half = " ".join(text.split()), MESSAGE_LENGTH // 2
    # A long message starts with the measurements and ends with the comparison that failed. Both are needed.
    return text if len(text) <= MESSAGE_LENGTH else f"{text[:half]} ... {text[-half:]}"


def replay(report):
    """The generated case that failed, as Hypothesis prints it, with the line that repeats it."""
    lines = [line[1:] for line in str(report.longrepr).splitlines() if line.startswith("E ")]
    start = next((number for number, line in enumerate(lines) if REPLAY.search(line)), None)
    return "" if start is None else dedent("\n".join(lines[start:]))[:REPLAY_LENGTH]


def pytest_collectreport(report):
    if report.failed and "PYTEST_XDIST_WORKER" not in os.environ:
        write(test=named(report.nodeid), outcome="error", seconds=0, properties={}, message=failure_message(report))


def pytest_configure():
    """Measure the machine while nothing else runs on it: before the first test, and before the workers of pytest-xdist."""
    if "GITHUB_RUN_ID" in os.environ and "PYTEST_XDIST_WORKER" not in os.environ:
        write(machine=machine_speed.measure(), on=source())


phases = defaultdict(list)


def pytest_runtest_logreport(report):
    if "PYTEST_XDIST_WORKER" in os.environ:
        return  # The controller gets every worker's reports.
    phases[report.nodeid].append(report)
    if report.when != "teardown":
        return
    reports = phases.pop(report.nodeid)
    # A failure in setup or teardown is an error: the test itself did not say no.
    bad = next((phase for phase in reports if phase.failed), None)
    skipped = next((phase for phase in reports if phase.skipped), None)
    outcome = ("failed" if bad.when == "call" else "error") if bad else "skipped" if skipped else "passed"
    message = failure_message(bad or skipped) if bad or skipped else ""
    example = replay(bad) if bad else ""
    write(test=named(report.nodeid), on=source(), outcome=outcome, seconds=round(sum(phase.duration for phase in reports), 3),
          properties=dict(report.user_properties), message=message, **({"replay": example} if example else {}))


def pytest_sessionfinish(exitstatus):
    if "PYTEST_XDIST_WORKER" not in os.environ:
        write(shard=source(), status=int(exitstatus))


# Jobs that are not pytest runs

def screens_base(runs, now):
    """The commit of the last run whose screens passed, however old, so a new fault stays red until it is fixed.

    A run that did not pass hands on the commit it was compared with, so the base outlives the runs that the history
    drops. The first run of all, or one whose base is gone from the repository, uses main as it was 24 hours ago."""
    for run in reversed(runs):
        row = run["tests"].get("screens", {})
        base = run["sha"] if row.get("outcome") == "passed" else row.get("base")
        if base:
            if subprocess.run(["git", "cat-file", "-e", f"{base}^{{commit}}"]).returncode == 0:
                return base
            print(f"::warning::The last good commit {base} is gone from the repository")
            break
    return subprocess.run(
        ["git", "rev-list", "-1", "--first-parent", f"--before={(now - timedelta(days=1)).isoformat()}", "origin/main"],
        check=True, stdout=subprocess.PIPE, text=True).stdout.strip()


def load_result(output, profile):
    """(properties, message, Markdown) of a load run."""
    report = json.loads((output / f"{profile}.json").read_text(encoding="utf-8"))
    properties = {"requests": report["requests"], "requests_per_second": report["requests_per_second"]}
    for name, row in report["endpoints"].items():
        properties |= {f"{name} p95_ms": round(row["p95_ms"], 1), f"{name} error_rate": row["error_rate"]}
    properties |= {f"{name}_peak": row["peak"] for name, row in report["server"].items()}
    steps = [("normal day", "spell", report.get("spells", [])),
             *((part.replace("_", " "), size, (report.get(part) or {"steps": []})["steps"])
               for part, size in (("breaking_point", "writers"), ("saturation", "asked")))]
    for part, size, found in steps:
        for step in found:
            name = f"{part}, {step[size]}{ {'writers': ' planners', 'asked': ' pages a second'}.get(size, '')}:"
            properties |= {f"{name} {key}": step[key] for key in ("pages_per_second", "stored_per_second", "too_busy")}
            for key, value in (("home p95_ms", step["home_p95_ms"]), ("save p95_ms", step["p95_ms"])):
                if value is not None:
                    properties[f"{name} {key}"] = round(value, 1)
    if report["failures"] and all("HTTP 503 COMMAND_WRITE_TIMEOUT" in name for name in report["failures"]):
        properties["over_limit"] = ["save time"]
    message = "; ".join(f"{name} (x{count})" for name, count in report["failures"].items())
    return properties, message, (output / f"{profile}.md").read_text(encoding="utf-8")


def screens_result(output):
    """The same for the screens. Only words and numbers: pictures of the app stay out of public results."""
    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    faults, missing = summary.pop("faults"), summary.pop("missing")
    message = "; ".join([*(f"{fault['kind']} on {fault['seen_on']}" for fault in faults), *(f"no capture: {name}" for name in missing)])
    lines = [f"### Every screen: {summary['pictures']} pictures, {summary['changed']} changed, {summary['new_faults']} new faults", "",
             *table("New faults", ("Fault", "Where", "Detail", "Screens", "Seen on"), [
                 (code(fault["kind"]), code(fault["where"]), code(fault["detail"]), fault["screens"], code(fault["seen_on"]))
                 for fault in faults]),
             *table("Missing", ("Screen",), [(code(name),) for name in missing])]
    return summary, message, "\n".join(lines) + "\n"


def run_tool(output, now):
    """Run the job QUALITY_JOB names. Its record is written whatever happens, and its exit status is returned."""
    job, extra = source(), {}
    if job == "screens":
        base = screens_base(json.loads(Path(os.environ["QUALITY_PLAN"]).read_text(encoding="utf-8"))["runs"], now)
        print(f"Comparing with {base}", flush=True)
        extra = {"base": base}
        command = ["scripts/route_screens.py", "against", base, "--out", str(output), "--workers", "4", "--no-images"]
        result = screens_result
    else:
        profile = job.removeprefix("load-")
        command = ["-m", "scripts.performance_load_self", "--profile", profile, "--out", str(output)]
        result = lambda folder: load_result(folder, profile)
    write(planned=[job])
    write(machine=machine_speed.measure(), on=job)
    started = time.monotonic()
    status = subprocess.run([sys.executable, *command]).returncode
    seconds = round(time.monotonic() - started, 3)
    try:
        properties, message, text = result(output)
    except (OSError, ValueError, KeyError) as error:
        properties, message, text = {}, f"No usable result: {type(error).__name__}", ""
        status = status or 1
    write(test=job, on=job, outcome="failed" if status else "passed", seconds=seconds, properties=properties,
          message=(message or f"Exit status {status}; see the job log")[:MESSAGE_LENGTH] if status else "", **extra)
    write(shard=job, status=int(bool(status)))
    if text:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
            file.write(text)
    return status


# Reporting

def read_records(directory):
    """The planned tests, the result of each test, and the pytest exit status of each shard that finished."""
    planned, results, statuses = set(), {}, {}
    for path in sorted(Path(directory).rglob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if "planned" in row:
                planned.update(row["planned"])
            elif "machine" in row:
                continue
            elif "status" in row:
                statuses[row["shard"]] = row["status"]
            else:
                results[row.pop("test")] = row
    return planned, results, statuses


def read_machines(directory):
    """{shard or job: its machine}."""
    rows = [json.loads(line) for path in sorted(Path(directory).rglob("*.jsonl")) for line in path.read_text(encoding="utf-8").splitlines()]
    return {str(row["on"]): row["machine"] for row in rows if "machine" in row}


def known_issues(test, row):
    """The issues of a failure whose every breach is known. A new breach, or any other fault, in the same test is new."""
    limits, over = KNOWN.get(test.partition("[")[0], {}), row["properties"].get("over_limit") or []
    return sorted({limits[name] for name in over}) if over and row["outcome"] == "failed" and limits.keys() >= set(over) else []


def short(properties):
    """Property values small enough to keep for every run. The run's own records hold the long ones in full."""
    return {name: value if len(json.dumps(value)) <= PROPERTY_LENGTH else "(too long to keep)"
            for name, value in properties.items()}


def timings(row):
    """Every time a result holds, in seconds, and every peak, in its own unit."""
    found = {"duration": row["seconds"]}
    for name, value in row["properties"].items():
        if (TIMING.search(name) or name.endswith("_peak")) and isinstance(value, (int, float)) and not isinstance(value, bool):
            found[name] = value / 1000 if "_ms" in name else value
    return found


def margin(name):
    """The least difference from the median worth reporting."""
    return HIGHER_PEAK if name.endswith("_peak") else SLOWER_P95_SECONDS if name.endswith("p95_ms") else SLOWER_SECONDS


def weekly_only(test):
    return bool(WEEKLY_ONLY.search(test)) or JOBS.get(test.partition(":")[0]) == "weekly"


def measured(test, row):
    """Whether its times mean something: a test that passed or only missed a limit, or a tool that ran to its end."""
    return row["outcome"] == "passed" or bool(row["properties"].get("over_limit")) or (test in JOBS and bool(row["properties"]))


def lane_medians(runs, lane):
    """{test: {timing: (median, how many runs)}} over the recent measured results in one lane."""
    samples = defaultdict(lambda: defaultdict(list))
    for run in [run for run in runs if run["lane"] == lane][-RECENT_RUNS:]:
        for test, row in run["tests"].items():
            if measured(test, row):
                for name, value in timings(row).items():
                    samples[test][name].append(value)
    return {test: {name: (median(values), len(values)) for name, values in found.items()}
            for test, found in samples.items()}


def compare(planned, results, statuses, plan):
    """Everything the report says about this run. Only "slower", "gone" and "skipped" leave the lane green."""
    lane, runs = plan["lane"], plan["runs"]
    medians = lane_medians(runs, lane)
    problems = [plan["problem"]] if plan["problem"] else []
    if not planned:
        problems.append("No test was planned.")
    due = {**{number: f"Shard {number}" for number in range(1, SHARDS + 1)},
           **{job: f"Job {job}" for job, first in JOBS.items() if first == "daily" or lane == "weekly"}}
    for number, name in due.items():
        if number not in statuses:
            problems.append(f"{name} did not finish.")
        elif statuses[number] not in (0, 1):
            problems.append(f"{name} stopped with pytest exit status {statuses[number]}.")
    earlier = {name: next((run["tests"] for run in reversed(runs) if run["lane"] == name), {}) for name in LANES}
    failing = lambda rows: {test: row for test, row in rows.items() if row["outcome"] in ("failed", "error")}
    slower = [(test, name, value, *medians[test][name]) for test, row in results.items() if measured(test, row)
              for name, value in timings(row).items() if name in medians.get(test, {})
              and value > medians[test][name][0] * SLOWER_RATIO and value - medians[test][name][0] > margin(name)]
    return {
        "problems": problems, "failed": failing(results), "unfinished": sorted(planned - results.keys()),
        # A green daily run says nothing about what only the weekly lane runs.
        "carried": {} if lane == "weekly" else {test: row for test, row in failing(earlier["weekly"]).items()
                                                if weekly_only(test)},
        "slower": sorted(slower, key=lambda row: -row[2] / max(row[3], 0.001)),
        "gone": sorted(earlier[lane].keys() - planned - results.keys()),
        "skipped": {test: row for test, row in results.items() if row["outcome"] == "skipped"},
        "medians": medians,
    }


def is_green(found):
    return not any(found[key] for key in ("problems", "failed", "unfinished", "carried"))


def code(text):
    """Test output as inert Markdown that fits a table cell: no links, no mentions, no broken columns."""
    return "`" + str(text).replace("`", "'").replace("|", "\\|").replace("\n", " ") + "`" if str(text) else ""


def table(title, headers, rows):
    if not rows:
        return []
    return [f"### {title}", "", f"| {' | '.join(headers)} |", f"|{' --- |' * len(headers)}",
            *(f"| {' | '.join(map(str, row))} |" for row in rows), ""]


def replays(rows):
    """Each generated case that failed, ready to paste into @example(...) or above the test."""
    found = [(test, row["replay"]) for test, row in sorted(rows.items()) if row.get("replay")]
    return [line for test, text in found for line in (
        f"### Replay {code(test)}", "", "~~~~text", text.replace("~~~~", "~ ~ ~ ~"), "~~~~", "")]


def render(lane, run_url, results, found, machines=None):
    """The report without and with the table of all results. The first is short enough for an issue."""
    usual = lambda test: f"{found['medians'][test]['duration'][0]:.1f}" if test in found["medians"] else ""
    result_row = lambda test, row: (code(test), row["outcome"], f"{row['seconds']:.1f}", usual(test), code(row["message"]))
    headers = ("Test", "Result", "Seconds", "Median", "Message")
    machines = machines or {}
    on = lambda row: machine_speed.note(machines[str(row["on"])]) if str(row.get("on")) in machines else ""
    red = {**found["carried"], **found["failed"]}
    issues = {test: known for test, row in red.items() if (known := known_issues(test, row))}
    new = {test: row for test, row in found["failed"].items() if test not in issues}
    counts = defaultdict(int)
    for row in results.values():
        counts[row["outcome"]] += 1
    counted = ", ".join(f"{count} {outcome}" for outcome, count in sorted(counts.items())) or "no results"
    lines = [f"## Quality lane, {lane}: {'green' if is_green(found) else 'needs attention'}", "",
             f"[This run]({run_url}): {counted}, {len(found['unfinished'])} without a result.", "",
             *(f"- **{problem}**" for problem in found["problems"]), *([""] if found["problems"] else []),
             *([f"**New: {len(new)}. Known, with an open issue: {len(issues)}.** Both count as failed.", ""] if red else []),
             *table("New failures", (*headers, "Machine"), [(*result_row(test, row), on(row)) for test, row in sorted(new.items())]),
             *table("Known failures", (*headers, "Machine", "Issue"), [
                 (*result_row(test, red[test]), on(red[test]), " ".join(f"#{number}" for number in known))
                 for test, known in sorted(issues.items())]),
             *replays({**found["carried"], **found["failed"]}),
             *table("Missing: planned but without a result", ("Test",), [(code(test),) for test in found["unfinished"]]),
             *table("Still failing since the last weekly run", headers,
                    [result_row(*item) for item in sorted(found["carried"].items()) if item[0] not in issues]),
             *table(f"Slower or higher than {SLOWER_RATIO} times the {lane} median (does not fail the lane)",
                    ("Test", "Measure", "Seconds, MiB or count", "Median", "Runs"),
                    [(code(test), code(name), f"{value:.2f}", f"{usual:.2f}", count)
                     for test, name, value, usual, count in found["slower"]]),
             *table("Missing: in the last run of this lane, no longer planned", ("Test",),
                    [(code(test),) for test in found["gone"]]),
             *table(f"Machines (slow above {machine_speed.SLOW_SECONDS} s, a provisional limit; only a remark)",
                    ("Shard or job", "Processor", "Fixed work alone, s", "On every processor at once, s"),
                    [(code(name), code(machine["processor"]), machine["alone_seconds"], machine["together_seconds"])
                     for name, machine in sorted(machines.items())]),
             *table("Skipped", headers, [result_row(*item) for item in sorted(found["skipped"].items())])]
    if not found["medians"]:
        lines += [f"No earlier {lane} run is recorded, so there is nothing to compare with yet.", ""]
    everything = table("All results", ("Test", "Result", "Seconds", "Median", "Recorded values"), [
        (*result_row(test, row)[:4], code(json.dumps(row["properties"])) if row["properties"] else "")
        for test, row in sorted(results.items(), key=lambda item: -item[1]["seconds"])])
    return "\n".join(lines), "\n".join([*lines, *everything])


def extend(runs, run):
    """The history with this run. A second attempt replaces the first, and each lane keeps its newest runs."""
    runs = [*(old for old in runs if old["run"] != run["run"]), run]
    return [old for lane in LANES for old in [run for run in runs if run["lane"] == lane][-KEPT_RUNS:]]


def report(plan_path, records, output, run):
    """Write summary.md, alert.json and, unless the old history was unreadable, history.json. True when green."""
    try:
        planned_lane = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        planned_lane = {"lane": "daily", "at": None, "runs": [], "problem": f"There is no usable plan: {type(error).__name__}"}
    planned, results, statuses = read_records(records)
    machines = read_machines(records)
    results = {test: {**row, "properties": short(row["properties"])} for test, row in results.items()}
    found = compare(planned, results, statuses, planned_lane)
    brief, full = render(planned_lane["lane"], run["url"], results, found, machines)
    output.mkdir(parents=True, exist_ok=True)
    (output / "summary.md").write_text(full, encoding="utf-8")
    (output / "alert.json").write_text(json.dumps({"green": is_green(found), "body": brief}), encoding="utf-8")
    if not planned_lane["problem"]:
        # Writing a new history over one that could not be read would lose it.
        # The time of planning, not of this report, says which week the run belongs to.
        runs = extend(planned_lane["runs"], {**run, "lane": planned_lane["lane"], "at": planned_lane["at"], "tests": results,
                                               "machines": machines})
        (output / "history.json").write_text(json.dumps({"runs": sorted(runs, key=lambda run: run["at"])}),
                                             encoding="utf-8")
    return is_green(found)


# The alert issue

def alert(repository, output, run_url, history_saved, call=gh):
    """Keep one issue for this lane: open and current while it is red, closed by the next green run."""
    try:
        result = json.loads((output / "alert.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result = {"green": False, "body": f"[This run]({run_url}) could not build its report."}
    if not history_saved:
        result = {"green": False, "body": f"**This run's history was not saved.**\n\n{result['body']}"}
    # Anyone can write the marker in an issue of their own, so only this workflow's issues count.
    listed = call("api", "--paginate", "--jq", ".[] | {number, state, body, pull_request}",
                  f"repos/{repository}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100")
    ours = [issue for issue in map(json.loads, listed.splitlines())
            if MARKER in (issue["body"] or "") and not issue["pull_request"]]
    issue = max(ours, key=lambda issue: (issue["state"] == "open", issue["number"]), default=None)
    body = f"{MARKER}\n{result['body']}"[:ISSUE_LENGTH]
    if result["green"]:
        if issue is None or issue["state"] != "open":
            return "nothing to close"
        change = {"title": TITLE, "body": body, "state": "closed", "state_reason": "completed"}
    elif issue is None:
        call("api", "--method", "POST", f"repos/{repository}/issues", "--input", "-", body={"title": TITLE, "body": body})
        return "opened"
    else:
        change = {"title": TITLE, "body": body, "state": "open"}
    call("api", "--method", "PATCH", f"repos/{repository}/issues/{issue['number']}", "--input", "-", body=change)
    return f"{'closed' if result['green'] else 'updated'} #{issue['number']}"


def main():
    parser = argparse.ArgumentParser(description="Plan, run a job of, report on or raise the alert for the quality lane.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, options in {"plan": ("plan",), "tool": ("output",),
                          "report": ("plan", "records", "output"), "alert": ("output",)}.items():
        command = commands.add_parser(name)
        for option in options:
            command.add_argument(f"--{option}", type=Path, required=True)
    options = parser.parse_args()
    environment, now = os.environ, datetime.now(timezone.utc)
    repository, run_id = environment["GITHUB_REPOSITORY"], environment["GITHUB_RUN_ID"]
    run_url = f"{environment['GITHUB_SERVER_URL']}/{repository}/actions/runs/{run_id}"
    if options.command == "plan":
        branch = environment.get("GITHUB_HEAD_REF") or environment["GITHUB_REF_NAME"]
        planned = plan(environment.get("QUALITY_LANE"), repository, branch, now)
        options.plan.write_text(json.dumps(planned), encoding="utf-8")
        with open(environment["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
            file.write(f"lane={planned['lane']}\n")
        print(f"{planned['lane']} lane, {len(planned['runs'])} recorded runs")
    elif options.command == "tool":
        raise SystemExit(run_tool(options.output, now))
    elif options.command == "report":
        run = {"run": run_id, "url": run_url, "sha": environment["GITHUB_SHA"]}
        green = report(options.plan, options.records, options.output, run)
        with open(environment["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
            file.write((options.output / "summary.md").read_text(encoding="utf-8"))
        raise SystemExit(0 if green else 1)
    else:
        print(alert(repository, options.output, run_url, environment["HISTORY_SAVED"] == "success"))


if __name__ == "__main__":
    main()
