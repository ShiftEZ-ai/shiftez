"""Run the speed and scale tests (cpu_budget and wall_benchmark) in their own CI lane, and record their numbers.

Every other CI job leaves these tests out. Here each runner works on one test at a time and never retries one. The
daily lane leaves out the largest synthetic department; the weekly lane, the first run of each week, has everything.

- plan    chooses the lane and fetches the history that the newest run on this branch left as an artifact
- plugin  (-p scripts.ci_quality) keeps one shard's tests and writes a JSON line for each result as it happens
- report  compares the results with the median of recent runs of the same lane and extends the history
- alert   opens, updates or closes the lane's one issue

A later job can join the lane by writing the same JSON lines and uploading them as quality-records-<name>.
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
import tempfile

from scripts.ci_shard_tests import pack, percentile_75

SHARDS = 8
MARKS = ("cpu_budget", "wall_benchmark")
LANES = ("daily", "weekly")
WEEKLY_ONLY = re.compile(r"\[(?:.*-)?(?:stress|xl)(?:-.*)?\]|largest_size")  # The 480-person department.
RECENT_RUNS = 10  # A median covers at most this many runs.
KEPT_RUNS = 30  # For each lane.
SLOWER_RATIO, SLOWER_SECONDS = 1.5, 0.5  # Hosted runners differ too much from each other for less to mean anything.
TIMING = re.compile(r"(?:seconds|_ms|_s|_cpu)(?:_median)?$")  # Recorded properties that are times.
MESSAGE_LENGTH, PROPERTY_LENGTH, ISSUE_LENGTH = 400, 2000, 60_000
HISTORY = "quality-history"
MARKER = "<!-- ci-quality-alert -->"
TITLE = "Speed and scale tests are failing"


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
    if not own:
        return []
    run = max(own, key=lambda artifact: artifact["created_at"])["workflow_run"]["id"]
    with tempfile.TemporaryDirectory() as directory:
        call("run", "download", str(run), "--repo", repository, "--name", HISTORY, "--dir", directory)
        return json.loads((Path(directory) / "history.json").read_text(encoding="utf-8"))["runs"]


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

def write(**row):
    path = Path(os.environ["QUALITY_RECORDS"]) / f"tests-{os.environ['SHARD']}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(row, default=str) + "\n")


def pytest_collection_modifyitems(config, items):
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


def failure_message(report):
    crash = getattr(report.longrepr, "reprcrash", None)
    text = crash.message if crash else report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
    text, half = " ".join(text.split()), MESSAGE_LENGTH // 2
    # A long message starts with the measurements and ends with the comparison that failed. Both are needed.
    return text if len(text) <= MESSAGE_LENGTH else f"{text[:half]} ... {text[-half:]}"


def pytest_collectreport(report):
    if report.failed:
        write(test=report.nodeid, outcome="error", seconds=0, properties={}, message=failure_message(report))


phases = defaultdict(list)


def pytest_runtest_logreport(report):
    phases[report.nodeid].append(report)
    if report.when != "teardown":
        return
    reports = phases.pop(report.nodeid)
    # A failure in setup or teardown is an error: the test itself did not say no.
    bad = next((phase for phase in reports if phase.failed), None)
    skipped = next((phase for phase in reports if phase.skipped), None)
    outcome = ("failed" if bad.when == "call" else "error") if bad else "skipped" if skipped else "passed"
    message = failure_message(bad or skipped) if bad or skipped else ""
    write(test=report.nodeid, outcome=outcome, seconds=round(sum(phase.duration for phase in reports), 3),
          properties=dict(report.user_properties), message=message)


def pytest_sessionfinish(exitstatus):
    write(shard=int(os.environ["SHARD"]), status=int(exitstatus))


# Reporting

def read_records(directory):
    """The planned tests, the result of each test, and the pytest exit status of each shard that finished."""
    planned, results, statuses = set(), {}, {}
    for path in sorted(Path(directory).rglob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if "planned" in row:
                planned.update(row["planned"])
            elif "status" in row:
                statuses[row["shard"]] = row["status"]
            else:
                results[row.pop("test")] = row
    return planned, results, statuses


def short(properties):
    """Property values small enough to keep for every run. The run's own records hold the long ones in full."""
    return {name: value if len(json.dumps(value)) <= PROPERTY_LENGTH else "(too long to keep)"
            for name, value in properties.items()}


def timings(row):
    """Every time a result holds, in seconds."""
    found = {"duration": row["seconds"]}
    for name, value in row["properties"].items():
        if TIMING.search(name) and isinstance(value, (int, float)) and not isinstance(value, bool):
            found[name] = value / 1000 if "_ms" in name else value
    return found


def lane_medians(runs, lane):
    """{test: {timing: (median, how many runs)}} over the recent passes in one lane."""
    samples = defaultdict(lambda: defaultdict(list))
    for run in [run for run in runs if run["lane"] == lane][-RECENT_RUNS:]:
        for test, row in run["tests"].items():
            if row["outcome"] == "passed":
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
    for number in range(1, SHARDS + 1):
        if number not in statuses:
            problems.append(f"Shard {number} did not finish.")
        elif statuses[number] not in (0, 1):
            problems.append(f"Shard {number} stopped with pytest exit status {statuses[number]}.")
    earlier = {name: next((run["tests"] for run in reversed(runs) if run["lane"] == name), {}) for name in LANES}
    failing = lambda rows: {test: row for test, row in rows.items() if row["outcome"] in ("failed", "error")}
    slower = [(test, name, value, *medians[test][name]) for test, row in results.items() if row["outcome"] == "passed"
              for name, value in timings(row).items() if name in medians.get(test, {})
              and value > medians[test][name][0] * SLOWER_RATIO and value - medians[test][name][0] > SLOWER_SECONDS]
    return {
        "problems": problems, "failed": failing(results), "unfinished": sorted(planned - results.keys()),
        # A green daily run says nothing about what only the weekly lane runs.
        "carried": {} if lane == "weekly" else {test: row for test, row in failing(earlier["weekly"]).items()
                                                if WEEKLY_ONLY.search(test)},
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


def render(lane, run_url, results, found):
    """The report without and with the table of all results. The first is short enough for an issue."""
    usual = lambda test: f"{found['medians'][test]['duration'][0]:.1f}" if test in found["medians"] else ""
    result_row = lambda test, row: (code(test), row["outcome"], f"{row['seconds']:.1f}", usual(test), code(row["message"]))
    headers = ("Test", "Result", "Seconds", "Median", "Message")
    counts = defaultdict(int)
    for row in results.values():
        counts[row["outcome"]] += 1
    counted = ", ".join(f"{count} {outcome}" for outcome, count in sorted(counts.items())) or "no results"
    lines = [f"## Speed and scale tests, {lane}: {'green' if is_green(found) else 'needs attention'}", "",
             f"[This run]({run_url}): {counted}, {len(found['unfinished'])} without a result.", "",
             *(f"- **{problem}**" for problem in found["problems"]), *([""] if found["problems"] else []),
             *table("Failed", headers, [result_row(*item) for item in sorted(found["failed"].items())]),
             *table("Missing: planned but without a result", ("Test",), [(code(test),) for test in found["unfinished"]]),
             *table("Still failing since the last weekly run", headers,
                    [result_row(*item) for item in sorted(found["carried"].items())]),
             *table(f"Slower than {SLOWER_RATIO} times the {lane} median (does not fail the lane)",
                    ("Test", "Time", "Seconds", "Median", "Runs"),
                    [(code(test), code(name), f"{value:.2f}", f"{usual:.2f}", count)
                     for test, name, value, usual, count in found["slower"]]),
             *table("Missing: in the last run of this lane, no longer planned", ("Test",),
                    [(code(test),) for test in found["gone"]]),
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
    results = {test: {**row, "properties": short(row["properties"])} for test, row in results.items()}
    found = compare(planned, results, statuses, planned_lane)
    brief, full = render(planned_lane["lane"], run["url"], results, found)
    output.mkdir(parents=True, exist_ok=True)
    (output / "summary.md").write_text(full, encoding="utf-8")
    (output / "alert.json").write_text(json.dumps({"green": is_green(found), "body": brief}), encoding="utf-8")
    if not planned_lane["problem"]:
        # Writing a new history over one that could not be read would lose it.
        # The time of planning, not of this report, says which week the run belongs to.
        runs = extend(planned_lane["runs"], {**run, "lane": planned_lane["lane"], "at": planned_lane["at"], "tests": results})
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
        change = {"body": body, "state": "closed", "state_reason": "completed"}
    elif issue is None:
        call("api", "--method", "POST", f"repos/{repository}/issues", "--input", "-", body={"title": TITLE, "body": body})
        return "opened"
    else:
        change = {"body": body, "state": "open"}
    call("api", "--method", "PATCH", f"repos/{repository}/issues/{issue['number']}", "--input", "-", body=change)
    return f"{'closed' if result['green'] else 'updated'} #{issue['number']}"


def main():
    parser = argparse.ArgumentParser(description="Plan, report on or raise the alert for the speed and scale lane.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, options in {"plan": ("plan",), "report": ("plan", "records", "output"), "alert": ("output",)}.items():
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
        print(f"{planned['lane']} lane, {len(planned['runs'])} recorded runs")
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
