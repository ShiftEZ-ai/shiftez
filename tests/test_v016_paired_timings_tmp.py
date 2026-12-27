"""Temporary single-runner paired timings for the v0.1.6 QA comparison."""
from contextlib import contextmanager
import cProfile
import io
import json
import math
import os
from pathlib import Path
import pstats
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time

import pytest


SIDE_A_SHA = "355d3e1a3a4d55202a6e82731f1b3966570870fa"
SIDE_B_SHA = "c3cf4201a4b0f49154dcb433055b618f2c35b274"
SIDE_C_SHA = "0effde35dc689f0b2a6eaff53a07657a409fa44e"
REPOSITORY = "https://github.com/ShiftEZ-ai/shiftez.git"


def _emit(message):
    print(message, file=sys.__stdout__, flush=True)


def _safe_environment():
    environment = {
        key: value for key, value in os.environ.items()
        if not key.startswith("COV_") and "COVERAGE" not in key.upper()
    }
    environment["PYTHONHASHSEED"] = "12345"
    environment["ROTA_ENV"] = "test"
    environment["ROTA_ALLOW_DISPOSABLE_TEST_DB"] = "yes"
    environment.pop("SCALE_CPROFILE", None)
    environment.pop("SCALE_PROFILE", None)
    return environment


def _run_checked(arguments, *, cwd=None, stdout=None):
    completed = subprocess.run(arguments, cwd=cwd, env=_safe_environment(), stdout=stdout,
                               stderr=subprocess.PIPE, check=False)
    if completed.returncode:
        raise RuntimeError(f"temporary benchmark command failed with exit code {completed.returncode}")
    return completed


def _unpack_sources(directory):
    git_directory = Path(directory) / "source-git"
    git_directory.mkdir()
    _run_checked(["git", "init", "--quiet", str(git_directory)])
    _run_checked(["git", "-C", str(git_directory), "remote", "add", "origin", REPOSITORY])
    _run_checked(["git", "-C", str(git_directory), "fetch", "--no-tags", "--depth=1", "origin",
                  SIDE_A_SHA, SIDE_B_SHA, SIDE_C_SHA])
    roots = {}
    for label, revision in (("a", SIDE_A_SHA), ("b", SIDE_B_SHA), ("c", SIDE_C_SHA)):
        root = Path(directory) / f"paired_{label}"
        root.mkdir()
        archive = subprocess.run(["git", "-C", str(git_directory), "archive", revision],
                                 env=_safe_environment(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 check=False)
        if archive.returncode:
            raise RuntimeError(f"temporary source archive failed with exit code {archive.returncode}")
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as bundle:
            bundle.extractall(root)
        roots[label] = root
    return roots



_DRIVER = r'''"""Temporary driver generated outside the repository by the paired timing test."""
import argparse
import cProfile
import gc
import io
import json
import math
import os
import pstats
import time
from collections import Counter
from contextlib import contextmanager

import pytest
from sqlalchemy import event
from tests.test_replace_ranking import department_150


@contextmanager
def statement_counter(engine):
    count = 0
    def before_cursor_execute(_connection, _cursor, _statement, _parameters, _context, _many):
        nonlocal count
        count += 1
    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield lambda: count
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)


def _ranking(scale_harness, department_150, profile=False):
    from tests.test_replace_ranking import _reuse_department_150, best_replacements, ranking_rota
    with pytest.MonkeyPatch.context() as monkeypatch:
        _reuse_department_150(monkeypatch, department_150)
        harness = scale_harness("h")
        source, targets, people = ranking_rota(harness)
        best_replacements(source, dict([next(iter(targets.items()))]), people)
        gc.collect()
        started_wall = time.perf_counter()
        started_cpu = time.process_time()
        profiler = cProfile.Profile() if profile else None
        if profiler:
            profiler.enable()
        best_replacements(source, targets, people)
        if profiler:
            profiler.disable()
        result = {"cpu": time.process_time() - started_cpu, "wall": time.perf_counter() - started_wall, "sql": 0}
        return result, profiler


def _interactive(scale_harness, profile=False):
    from tests.test_backend_scale import interactive_path_measurement
    with pytest.MonkeyPatch.context() as monkeypatch:
        harness = scale_harness("pg")
        with statement_counter(harness.app.state.engine) as statements:
            profiler = cProfile.Profile() if profile else None
            if profiler:
                profiler.enable()
            _, metrics, _, _ = interactive_path_measurement(harness, monkeypatch)
            if profiler:
                profiler.disable()
            outer_sql = statements()
    selected = {}
    for name in ("preview", "add"):
        measured = metrics[name]
        selected[name] = {"cpu": measured["cpu_seconds"], "wall": measured["wall_seconds"],
                          "sql": sum(measured["sql"].values()), "outer_sql": outer_sql}
    return selected, profiler


def _fairness(scale_harness, profile=False):
    from apps.api.services import person_fairness
    from apps.api.db import transaction
    from tests.test_backend_reads_scale import measure, read_department
    with pytest.MonkeyPatch.context() as monkeypatch:
        harness = scale_harness("pg")
        workspace = read_department(harness, goals=True, quota=True)
        with transaction(harness.app.state.engine) as db:
            data = person_fairness.domain_snapshot(db, db.get(__import__("apps.api.models", fromlist=["Workspace"]).Workspace,
                                                               workspace["id"]), current_scheduling=True)
        person = data["shifts"][0]["participants"][0]["person_id"]
        with statement_counter(harness.app.state.engine) as statements:
            profiler = cProfile.Profile() if profile else None
            operation = lambda: harness.get("coordinator", f"/api/people/{person}/fairness?workspace_id={workspace['id']}")
            if profiler:
                profiler.enable()
            _, metrics = measure(harness, "paired-person-fairness", operation, monkeypatch,
                                 target=(person_fairness, "standing"))
            if profiler:
                profiler.disable()
            exact_sql = statements()
        return {"cpu": metrics["cpu_seconds"], "wall": metrics["wall_seconds"],
                "sql": sum(metrics["sql"].values()), "outer_sql": exact_sql}, profiler


def _issues(scale_harness, profile=False):
    from apps.api.services import staffing
    from tests.test_resolve_issues import best_replacements, department_rota
    with pytest.MonkeyPatch.context() as monkeypatch:
        harness = scale_harness("h")
        source, targets, people = department_rota(harness)
        best_replacements(source, dict([next(iter(targets.items()))]), people)
        gc.collect()
        checks = []
        real = staffing.evaluate
        monkeypatch.setattr(staffing, "evaluate", lambda value, **kwargs: checks.append(1) or real(value, **kwargs))
        with statement_counter(harness.app.state.engine) as statements:
            started_wall = time.perf_counter()
            started_cpu = time.process_time()
            profiler = cProfile.Profile() if profile else None
            if profiler:
                profiler.enable()
            rows = best_replacements(source, targets, people)
            if profiler:
                profiler.disable()
            result = {"cpu": time.process_time() - started_cpu, "wall": time.perf_counter() - started_wall,
                      "sql": statements(), "rows": len(rows), "checks": len(checks)}
        return result, profiler


def _thousand_line_check(scale_harness, profile=False):
    """Run the exact 1,000-line workload from test_rule_read_rc12 on the API."""
    import gc
    from datetime import date
    from sqlalchemy import insert
    from apps.api import models as models_module
    from apps.api.db import transaction
    from tests.test_rule_read_rc12 import U, workload_lines

    with pytest.MonkeyPatch.context() as monkeypatch:
        harness = scale_harness("pg")
        people = [U(f"rc12-check-person-{n}") for n in range(150)]
        with transaction(harness.app.state.engine, write=True) as db:
            db.execute(insert(models_module.Person), [
                {"id": pid, "organisation_id": harness.seed["organisation_id"],
                 "display_name": f"Synthetic person {n}"}
                for n, pid in enumerate(people)
            ])
            db.execute(insert(models_module.Membership), [
                {"person_id": pid, "department_id": harness.seed["department_id"],
                 "category_id": harness.seed["category"], "starts_on": date(2020, 1, 1)}
                for pid in people
            ])
        payload = {"catalogue_version": 2, "lines": workload_lines(people)}
        gc.collect()
        with statement_counter(harness.app.state.engine) as statements:
            started_wall = time.perf_counter()
            started_cpu = time.process_time()
            profiler = cProfile.Profile() if profile else None
            if profiler:
                profiler.enable()
            response = harness.client("coordinator").post(
                "/api/rules/catalogue/workload_limit/check", json=payload)
            if profiler:
                profiler.disable()
            elapsed_cpu = time.process_time() - started_cpu
            elapsed_wall = time.perf_counter() - started_wall
            sql = statements()
        if response.status_code != 200:
            raise RuntimeError(f"thousand-line rule check failed with HTTP {response.status_code}")
        result = response.json()
        if result.get("issues") or result.get("duplicates") or result.get("warnings"):
            raise RuntimeError("thousand-line rule check returned unexpected findings")
        if len(result.get("reach_details", {}).get("lines", [])) != 1000:
            raise RuntimeError("thousand-line rule check returned the wrong line count")
        return {"cpu": elapsed_cpu, "wall": elapsed_wall, "sql": sql,
                "lines": len(result["reach_details"]["lines"])}, profiler


def _profile_lines(profiler):
    if profiler is None:
        return []
    lines = []
    for sort_name in ("cumulative", "tottime"):
        stream = io.StringIO()
        pstats.Stats(profiler, stream=stream).sort_stats(sort_name).print_stats(15)
        lines.append((sort_name, stream.getvalue()))
    return lines


def test_driver(scale_harness, request):
    task = os.environ["PAIRED_TASK"]
    profile = os.environ.get("PAIRED_PROFILE") == "1"
    warmup = os.environ.get("PAIRED_WARMUP") == "1"
    department_150 = request.getfixturevalue("department_150") if task == "ranking" else None
    print(f"__PAIRED_PROGRESS__ start {task} warmup={warmup}", flush=True)
    if task == "ranking":
        result, profiler = _ranking(scale_harness, department_150, profile)
    elif task == "interactive":
        result, profiler = _interactive(scale_harness, profile)
    elif task == "fairness":
        result, profiler = _fairness(scale_harness, profile)
    elif task == "issues":
        result, profiler = _issues(scale_harness, profile)
    elif task == "thousand_line_check":
        result, profiler = _thousand_line_check(scale_harness, profile)
    else:
        raise RuntimeError("unknown temporary paired timing task")
    if not warmup:
        for sort_name, report in _profile_lines(profiler):
            print("__PAIRED_PROFILE__" + json.dumps({"task": task, "sort": sort_name,
                                                       "report": report}), flush=True)
        print("__PAIRED_RESULT__" + json.dumps(result, sort_keys=True), flush=True)
    print(f"__PAIRED_PROGRESS__ done {task} warmup={warmup}", flush=True)
'''


def _write_driver(root):
    path = root / "tests" / "test_paired_driver_tmp.py"
    path.write_text(_DRIVER, encoding="utf-8")
    return path


def _invoke(root, task, *, warmup=False, profile=False):
    driver = _write_driver(root)
    arguments = [sys.executable, "-m", "pytest", str(driver), "-q", "-s", "--disable-warnings"]
    environment = _safe_environment()
    environment["PYTHONPATH"] = str(root)
    environment["PAIRED_TASK"] = task
    environment["PAIRED_WARMUP"] = "1" if warmup else "0"
    environment["PAIRED_PROFILE"] = "1" if profile else "0"
    process = subprocess.Popen(arguments, cwd=root, env=environment, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=1)
    result = None
    profile_text = []
    for line in process.stdout:
        line = line.rstrip("\n")
        if line.startswith("__PAIRED_RESULT__"):
            result = json.loads(line.removeprefix("__PAIRED_RESULT__"))
        elif line.startswith("__PAIRED_PROFILE__"):
            payload = json.loads(line.removeprefix("__PAIRED_PROFILE__"))
            profile_text.append(payload)
            _emit(f"cProfile {payload['task']} {payload['sort']}")
            for report_line in payload["report"].splitlines():
                _emit(report_line.replace(str(root), "<paired-tree>"))
        elif line.startswith("__PAIRED_PROGRESS__"):
            _emit(line)
    return_code = process.wait()
    if return_code or (not warmup and result is None):
        raise RuntimeError(f"paired benchmark subprocess failed for {task} with exit code {return_code}")
    return result, profile_text


def _calibrate(label):
    cpu_values, wall_values = [], []
    from scripts import machine_speed
    for _ in range(5):
        started = time.perf_counter()
        cpu_values.append(machine_speed.fixed_work())
        wall_values.append(time.perf_counter() - started)
    _emit(f"calibration {label} machine_speed.fixed_work() x5 "
          f"cpu_min={min(cpu_values):.3f} cpu_median={statistics.median(cpu_values):.3f} "
          f"wall_min={min(wall_values):.3f} wall_median={statistics.median(wall_values):.3f}")


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else math.inf


def _summarize(task, records, started, comparison="B"):
    ratios = [_ratio(record[comparison]["cpu"], record["A"]["cpu"]) for record in records]
    median_ratio = statistics.median(ratios)
    _emit(f"task {task} summary median_cpu_ratio={median_ratio:.4f} "
          f"ratios={[round(value, 4) for value in ratios]} "
          f"median_A_cpu={statistics.median(record['A']['cpu'] for record in records):.4f} "
          f"median_{comparison}_cpu={statistics.median(record[comparison]['cpu'] for record in records):.4f} "
          f"A_sql={[record['A']['sql'] for record in records]} "
          f"{comparison}_sql={[record[comparison]['sql'] for record in records]} "
          f"verdict={'same as v0.1.5' if median_ratio <= 1.10 else 'worse'}")
    _emit(f"task {task} elapsed_seconds={time.perf_counter() - started:.1f}")
    return median_ratio


@pytest.mark.postgres
def test_v016_paired_timings_one_runner(capsys):
    """Run the requested five-pair alternating comparison and keep it observational."""
    with capsys.disabled():
        fetched = subprocess.run(["git", "fetch", "origin", "main"], cwd=Path.cwd(),
                                 env=_safe_environment(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if fetched.returncode:
            raise RuntimeError("git fetch origin main failed")
        main_sha = subprocess.check_output(["git", "rev-parse", "origin/main"], cwd=Path.cwd(),
                                           env=_safe_environment(), text=True).strip()
        _emit(f"origin/main={main_sha} side_c={SIDE_C_SHA}")
        with tempfile.TemporaryDirectory(prefix="paired-timings-") as temporary:
            roots = _unpack_sources(temporary)
            _calibrate("start")
            started = time.perf_counter()
            pair_order = (("A", "B"), ("B", "A"), ("A", "B"), ("B", "A"), ("A", "B"))

            def run_task(name, child_task, sides=("A", "B"), orders=pair_order):
                for side in sides:
                    _emit(f"warmup task {name} {side}")
                    _invoke(roots[side.lower()], child_task, warmup=True)
                task_records = []
                for pair, order in enumerate(orders, 1):
                    values = {side: _invoke(roots[side.lower()], child_task)[0] for side in order}
                    task_records.append(values)
                    comparison = sides[1]
                    _emit(f"pair {pair} order={' '.join(order)} task={name} "
                          f"A_cpu_s={values['A']['cpu']:.4f} {comparison}_cpu_s={values[comparison]['cpu']:.4f} "
                          f"cpu_ratio ({comparison}/A)={_ratio(values[comparison]['cpu'], values['A']['cpu']):.4f} "
                          f"A_wall_s={values['A']['wall']:.4f} {comparison}_wall_s={values[comparison]['wall']:.4f} "
                          f"A_sql={values['A']['sql']} {comparison}_sql={values[comparison]['sql']}")
                ratio = _summarize(name, task_records, started, sides[1])
                if ratio > 1.10:
                    _emit(f"cProfile Side {sides[1]} task={name}")
                    _invoke(roots[sides[1].lower()], child_task, profile=True)
                return task_records

            run_task("ranking", "ranking")

            _emit("warmup task preview and add A")
            _invoke(roots["a"], "interactive", warmup=True)
            _emit("warmup task preview and add B")
            _invoke(roots["b"], "interactive", warmup=True)
            interactive_records = {"preview": [], "add": []}
            for pair, order in enumerate(pair_order, 1):
                values = {side: _invoke(roots[side.lower()], "interactive")[0] for side in order}
                for label in ("preview", "add"):
                    task_values = {side: values[side][label] for side in ("A", "B")}
                    interactive_records[label].append(task_values)
                    _emit(f"pair {pair} order={' '.join(order)} task={label} "
                          f"A_cpu_s={task_values['A']['cpu']:.4f} B_cpu_s={task_values['B']['cpu']:.4f} "
                          f"cpu_ratio (B/A)={_ratio(task_values['B']['cpu'], task_values['A']['cpu']):.4f} "
                          f"A_wall_s={task_values['A']['wall']:.4f} B_wall_s={task_values['B']['wall']:.4f} "
                          f"A_sql={task_values['A']['sql']} B_sql={task_values['B']['sql']}")
            for label in ("preview", "add"):
                ratio = _summarize(label, interactive_records[label], started)
                if ratio > 1.10:
                    _emit(f"cProfile Side B task={label}")
                    _invoke(roots["b"], "interactive", profile=True)

            run_task("person fairness", "fairness")
            run_task("500 issues", "issues")
            run_task("thousand-line rule check (v0.1.5 vs c3cf4201a4)", "thousand_line_check")
            run_task("thousand-line rule check (v0.1.5 vs origin/main)", "thousand_line_check",
                     sides=("A", "C"),
                     orders=(("A", "C"), ("C", "A"), ("A", "C"), ("C", "A"), ("A", "C")))
            _calibrate("end")
