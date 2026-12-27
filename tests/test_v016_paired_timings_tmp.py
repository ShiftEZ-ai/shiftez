"""Temporary single-runner paired timings for the v0.1.6 QA comparison."""
from contextlib import ExitStack
import io
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import warnings

import pytest


SIDE_A_SHA = "355d3e1a3a4d55202a6e82731f1b3966570870fa"
SIDE_B_SHA = "c3cf4201a4b0f49154dcb433055b618f2c35b274"
SIDE_C_SHA = "0effde35dc689f0b2a6eaff53a07657a409fa44e"
REPOSITORY = "https://github.com/ShiftEZ-ai/shiftez.git"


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
    environment.pop("PYTEST_CURRENT_TEST", None)
    environment.pop("PYTEST_XDIST_WORKER", None)
    return environment


def _run_checked(arguments, *, cwd=None, stdout=None):
    completed = subprocess.run(arguments, cwd=cwd, env=_safe_environment(), stdout=stdout,
                               stderr=subprocess.PIPE, check=False)
    if completed.returncode:
        raise RuntimeError(f"temporary benchmark command failed with exit code {completed.returncode}")
    return completed


def _unpack_sources(directory, repository=REPOSITORY):
    git_directory = Path(directory) / "source-git"
    git_directory.mkdir()
    _run_checked(["git", "init", "--quiet", str(git_directory)])
    _run_checked(["git", "-C", str(git_directory), "remote", "add", "origin", repository])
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


_WORKER_SCRIPT = r'''"""Persistent JSON-lines benchmark worker running inside one unpacked revision."""
import argparse
from contextlib import ExitStack, contextmanager
import copy
import cProfile
from datetime import date
import gc
import io
import json
import os
from pathlib import Path
import pstats
import shutil
import signal
import sys
import tempfile
import time
import uuid


def _setup_protocol_channel():
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    protocol_out = os.fdopen(protocol_fd, "w", buffering=1, encoding="utf-8")
    sys.stdout = sys.stderr
    return protocol_out


def _sanitize_text(text, root_str, temp_str):
    cleaned = text
    for candidate, replacement in (
        (root_str, "<paired-tree>"),
        (str(Path(root_str).resolve()), "<paired-tree>"),
        (temp_str, "<tmp>"),
        (str(Path(temp_str).resolve()), "<tmp>"),
        (str(Path.home()), "<home>"),
        (str(sys.prefix), "<python>"),
    ):
        if candidate:
            cleaned = cleaned.replace(candidate, replacement)
    pg_url = os.environ.get("TEST_POSTGRES_URL")
    if pg_url:
        cleaned = cleaned.replace(pg_url, "<postgres-url>")
    return cleaned


def _profile_reports(profilers, root_str, temp_str):
    reports = []
    for label, profiler in profilers:
        if profiler is None:
            continue
        for sort_name in ("cumulative", "tottime"):
            stream = io.StringIO()
            pstats.Stats(profiler, stream=stream).sort_stats(sort_name).print_stats(15)
            reports.append({
                "task": label,
                "sort": sort_name,
                "report": _sanitize_text(stream.getvalue(), root_str, temp_str),
            })
    return reports


def _release_fastapi_endpoint_caches():
    try:
        from fastapi.dependencies import models as dependency_models
    except ImportError:
        return
    for name in ("_is_gen_callable_cached", "_is_async_gen_callable_cached", "_is_coroutine_callable_cached"):
        cached = getattr(dependency_models, name, None)
        if cached is not None and hasattr(cached, "cache_clear"):
            cached.cache_clear()


class WorkerContext:
    def __init__(self, root_path, temp_root, stack):
        import pytest
        from sqlalchemy import event, insert
        from tests import conftest

        self.root_path = Path(root_path).resolve()
        self.temp_root = Path(temp_root)
        self.stack = stack
        self.pytest = pytest
        self.event = event
        self.insert = insert
        self.conftest = conftest

        self._pg_worker_url = None
        self._pg_template = None
        self._sqlite_template = None

        self._department_150 = None
        self._ranking_inputs = None
        self._issues_inputs = None
        self._fairness_state = None
        self._fairness_stack = None
        self._rc12_state = None
        self._rc12_stack = None

    @contextmanager
    def statement_counter(self, engine):
        count = 0

        def before_cursor_execute(_connection, _cursor, _statement, _parameters, _context, _many):
            nonlocal count
            count += 1

        self.event.listen(engine, "before_cursor_execute", before_cursor_execute)
        try:
            yield lambda: count
        finally:
            self.event.remove(engine, "before_cursor_execute", before_cursor_execute)

    def _ensure_pg_template(self):
        if self._pg_template is None:
            url = self.conftest.disposable_postgres_url()
            self._pg_worker_url = self.stack.enter_context(
                self.conftest.postgres_database(url, "rota_worker_" + uuid.uuid4().hex)
            )
            self._pg_template = self.stack.enter_context(
                self.conftest.postgres_template(self._pg_worker_url)
            )
        return self._pg_worker_url, self._pg_template

    def _ensure_sqlite_template(self):
        if self._sqlite_template is None:
            self.conftest._load_integration_dependencies()
            template_dir = self.temp_root / "sqlite-template"
            template_dir.mkdir(parents=True, exist_ok=True)
            path = template_dir / "base.db"
            url = "sqlite:///" + str(path)
            self.conftest.migrate(url)
            engine = self.conftest.make_engine(url)
            try:
                with self.conftest.transaction(engine, write=True) as db:
                    seed = self.conftest.seed_demo(
                        db, {role: self.conftest.TEST_PASSWORD for role in self.conftest.ROLES}
                    )
            finally:
                engine.dispose()
            self._sqlite_template = (path, seed)
        return self._sqlite_template

    @contextmanager
    def fresh_harness(self, backend="pg"):
        if backend == "pg":
            worker_url, pg_template = self._ensure_pg_template()
            gen = self.conftest.postgres_harness(worker_url, pg_template)
            harness = next(gen)
            try:
                yield harness
            finally:
                try:
                    next(gen, None)
                finally:
                    _release_fastapi_endpoint_caches()
        elif backend == "sqlite":
            template = self._ensure_sqlite_template()
            db_dir = Path(tempfile.mkdtemp(dir=self.temp_root, prefix="sqlite-"))
            gen = self.conftest.sqlite_harness(db_dir, template)
            harness = next(gen)
            try:
                yield harness
            finally:
                try:
                    next(gen, None)
                finally:
                    _release_fastapi_endpoint_caches()
                    shutil.rmtree(db_dir, ignore_errors=True)
        else:
            raise ValueError(f"Unknown db backend: {backend}")

    def _ensure_department_150(self):
        if self._department_150 is None:
            from tests import scheduler_departments
            with self.fresh_harness("sqlite") as harness:
                data, _ = scheduler_departments.department(
                    harness, 11, people=150, days=28, rules="full", leave_rate=0.05, clinics=6
                )
            self._department_150 = data
        return self._department_150

    def _ensure_ranking_inputs(self):
        if self._ranking_inputs is None:
            from tests.test_replace_ranking import _reuse_department_150, ranking_rota
            dept = self._ensure_department_150()
            with self.pytest.MonkeyPatch.context() as monkeypatch:
                _reuse_department_150(monkeypatch, dept)
                with self.fresh_harness("sqlite") as harness:
                    self._ranking_inputs = ranking_rota(harness)
        return self._ranking_inputs

    def _ensure_issues_inputs(self):
        if self._issues_inputs is None:
            from tests.test_replace_ranking import _reuse_department_150
            from tests.test_resolve_issues import department_rota
            dept = self._ensure_department_150()
            with self.pytest.MonkeyPatch.context() as monkeypatch:
                _reuse_department_150(monkeypatch, dept)
                with self.fresh_harness("sqlite") as harness:
                    self._issues_inputs = department_rota(harness)
        return self._issues_inputs

    def _ensure_fairness_state(self, backend):
        if self._fairness_state is None or self._fairness_state[0] != backend:
            self.release("fairness")
            from apps.api import models as models_module
            from apps.api.db import transaction
            from apps.api.services import person_fairness
            from tests.test_backend_reads_scale import read_department

            local_stack = ExitStack()
            try:
                harness = local_stack.enter_context(self.fresh_harness(backend))
                workspace = read_department(harness, goals=True, quota=True)
                with transaction(harness.app.state.engine) as db:
                    data = person_fairness.domain_snapshot(
                        db, db.get(models_module.Workspace, workspace["id"]), current_scheduling=True
                    )
                person = data["shifts"][0]["participants"][0]["person_id"]
                harness.client("coordinator")
            except BaseException:
                local_stack.close()
                raise
            self._fairness_stack = local_stack
            self.stack.callback(self._close_fairness_stack)
            self._fairness_state = (backend, harness, workspace, person)
        return self._fairness_state[1:]

    def _close_fairness_stack(self):
        if self._fairness_stack is not None:
            stack = self._fairness_stack
            self._fairness_stack = None
            self._fairness_state = None
            stack.close()

    def _ensure_rc12_state(self, backend):
        if self._rc12_state is None or self._rc12_state[0] != backend:
            self.release("thousand_line_check")
            from apps.api import models as models_module
            from apps.api.db import transaction
            from tests.test_rule_read_rc12 import U, workload_lines

            local_stack = ExitStack()
            try:
                harness = local_stack.enter_context(self.fresh_harness(backend))
                people = [U(f"rc12-check-person-{n}") for n in range(150)]
                with transaction(harness.app.state.engine, write=True) as db:
                    db.execute(self.insert(models_module.Person), [
                        {"id": pid, "organisation_id": harness.seed["organisation_id"],
                         "display_name": f"Synthetic person {n}"}
                        for n, pid in enumerate(people)
                    ])
                    db.execute(self.insert(models_module.Membership), [
                        {"person_id": pid, "department_id": harness.seed["department_id"],
                         "category_id": harness.seed["category"], "starts_on": date(2020, 1, 1)}
                        for pid in people
                    ])
                client = harness.client("coordinator")
                payload = {"catalogue_version": 2, "lines": workload_lines(people)}
            except BaseException:
                local_stack.close()
                raise
            self._rc12_stack = local_stack
            self.stack.callback(self._close_rc12_stack)
            self._rc12_state = (backend, harness, client, payload)
        return self._rc12_state[1:]

    def _close_rc12_stack(self):
        if self._rc12_stack is not None:
            stack = self._rc12_stack
            self._rc12_stack = None
            self._rc12_state = None
            stack.close()

    def release(self, task):
        if task == "ranking":
            self._ranking_inputs = None
        elif task == "issues":
            self._issues_inputs = None
            self._department_150 = None
        elif task == "fairness":
            self._close_fairness_stack()
        elif task == "thousand_line_check":
            self._close_rc12_stack()
        gc.collect()

    def run_ranking(self, profile=False):
        from tests.test_replace_ranking import best_replacements

        base_source, base_targets, base_people = self._ensure_ranking_inputs()
        source = copy.deepcopy(base_source)
        targets = copy.deepcopy(base_targets)
        people = set(base_people)
        best_replacements(source, dict([next(iter(targets.items()))]), people)
        gc.collect()
        profiler = cProfile.Profile() if profile else None
        started_wall = time.perf_counter()
        started_cpu = time.process_time()
        if profiler:
            profiler.enable()
        best_replacements(source, targets, people)
        if profiler:
            profiler.disable()
        result = {
            "cpu": time.process_time() - started_cpu,
            "wall": time.perf_counter() - started_wall,
            "sql": 0,
        }
        return result, [("ranking", profiler)] if profiler else []

    def run_interactive(self, profile=False, db_backend="pg"):
        from tests import test_backend_scale

        if isinstance(profile, str):
            profile_targets = {profile}
        elif isinstance(profile, list):
            profile_targets = set(profile)
        elif profile:
            profile_targets = {"preview", "add"}
        else:
            profile_targets = set()

        profilers = {name: cProfile.Profile() for name in sorted(profile_targets)}
        with self.pytest.MonkeyPatch.context() as monkeypatch:
            if profilers:
                real_measure = test_backend_scale.measure

                def profiled_measure(h_arg, name, operation, *args, **kwargs):
                    target_profiler = profilers.get(name)
                    if target_profiler is not None:
                        def wrapped():
                            target_profiler.enable()
                            try:
                                return operation()
                            finally:
                                target_profiler.disable()
                        return real_measure(h_arg, name, wrapped, *args, **kwargs)
                    return real_measure(h_arg, name, operation, *args, **kwargs)

                monkeypatch.setattr(test_backend_scale, "measure", profiled_measure)

            with self.fresh_harness(db_backend) as harness:
                with self.statement_counter(harness.app.state.engine) as statements:
                    _, metrics, _, _ = test_backend_scale.interactive_path_measurement(harness, monkeypatch)
                    outer_sql = statements()

        selected = {}
        for name in ("preview", "add"):
            measured = metrics[name]
            selected[name] = {
                "cpu": measured["cpu_seconds"],
                "wall": measured["wall_seconds"],
                "sql": sum(measured["sql"].values()),
                "outer_sql": outer_sql,
            }
        return selected, list(profilers.items())

    def run_fairness(self, profile=False, db_backend="pg"):
        from apps.api.services import person_fairness
        from tests.test_backend_reads_scale import measure

        harness, workspace, person = self._ensure_fairness_state(db_backend)
        with self.pytest.MonkeyPatch.context() as monkeypatch:
            with self.statement_counter(harness.app.state.engine) as statements:
                profiler = cProfile.Profile() if profile else None

                def operation():
                    if profiler:
                        profiler.enable()
                    try:
                        return harness.get("coordinator", f"/api/people/{person}/fairness?workspace_id={workspace['id']}")
                    finally:
                        if profiler:
                            profiler.disable()

                _, metrics = measure(
                    harness, "paired-person-fairness", operation, monkeypatch,
                    target=(person_fairness, "standing"),
                )
                exact_sql = statements()
        result = {
            "cpu": metrics["cpu_seconds"],
            "wall": metrics["wall_seconds"],
            "sql": sum(metrics["sql"].values()),
            "outer_sql": exact_sql,
        }
        return result, [("person fairness", profiler)] if profiler else []

    def run_issues(self, profile=False):
        from apps.api.services import staffing
        from tests.test_resolve_issues import best_replacements

        base_source, base_targets, base_people = self._ensure_issues_inputs()
        source = copy.deepcopy(base_source)
        targets = copy.deepcopy(base_targets)
        people = set(base_people)
        best_replacements(source, dict([next(iter(targets.items()))]), people)
        gc.collect()
        checks = []
        real = staffing.evaluate
        with self.pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(staffing, "evaluate", lambda value, **kwargs: checks.append(1) or real(value, **kwargs))
            profiler = cProfile.Profile() if profile else None
            started_wall = time.perf_counter()
            started_cpu = time.process_time()
            if profiler:
                profiler.enable()
            rows = best_replacements(source, targets, people)
            if profiler:
                profiler.disable()
            result = {
                "cpu": time.process_time() - started_cpu,
                "wall": time.perf_counter() - started_wall,
                "sql": 0,
                "rows": len(rows),
                "checks": len(checks),
            }
        return result, [("500 issues", profiler)] if profiler else []

    def run_thousand_line_check(self, profile=False, db_backend="pg"):
        harness, client, payload = self._ensure_rc12_state(db_backend)
        gc.collect()
        with self.statement_counter(harness.app.state.engine) as statements:
            profiler = cProfile.Profile() if profile else None
            started_wall = time.perf_counter()
            started_cpu = time.process_time()
            if profiler:
                profiler.enable()
            response = client.post("/api/rules/catalogue/workload_limit/check", json=payload)
            if profiler:
                profiler.disable()
            elapsed_cpu = time.process_time() - started_cpu
            elapsed_wall = time.perf_counter() - started_wall
            sql = statements()
        if response.status_code != 200:
            raise RuntimeError(f"thousand-line rule check failed with HTTP {response.status_code}")
        body = response.json()
        if body.get("issues") or body.get("duplicates") or body.get("warnings"):
            raise RuntimeError("thousand-line rule check returned unexpected findings")
        if len(body.get("reach_details", {}).get("lines", [])) != 1000:
            raise RuntimeError("thousand-line rule check returned the wrong line count")
        result = {
            "cpu": elapsed_cpu,
            "wall": elapsed_wall,
            "sql": sql,
            "lines": len(body["reach_details"]["lines"]),
        }
        return result, [("thousand-line rule check", profiler)] if profiler else []


def main():
    protocol_out = _setup_protocol_channel()
    parser = argparse.ArgumentParser()
    parser.add_argument("--side", required=True)
    parser.add_argument("--root", required=True)
    args = parser.parse_args()

    root_resolved = Path(args.root).resolve()
    root_str = str(root_resolved)
    if root_str in sys.path:
        sys.path.remove(root_str)
    sys.path.insert(0, root_str)

    def handle_sigterm(_signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, handle_sigterm)

    import apps
    import packages
    if not Path(apps.__file__).resolve().is_relative_to(root_resolved):
        raise RuntimeError("worker imported apps outside paired tree")
    if not Path(packages.__file__).resolve().is_relative_to(root_resolved):
        raise RuntimeError("worker imported packages outside paired tree")

    temp_root = tempfile.mkdtemp(prefix=f"paired-worker-{args.side}-")
    stack = ExitStack()
    try:
        worker = WorkerContext(root_resolved, temp_root, stack)
        protocol_out.write(json.dumps({"event": "ready", "side": args.side}) + "\n")
        protocol_out.flush()

        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            request = json.loads(line)
            command = request.get("cmd")
            if command == "shutdown":
                break
            if command == "release":
                worker.release(request.get("task"))
                protocol_out.write(json.dumps({"ok": True}) + "\n")
                protocol_out.flush()
                continue
            if command != "run":
                protocol_out.write(json.dumps({"ok": False, "error": f"unknown command: {command}"}) + "\n")
                protocol_out.flush()
                continue

            task = request["task"]
            warmup = bool(request.get("warmup", False))
            profile = request.get("profile", False)
            db_backend = request.get("db_backend", "pg")
            try:
                if task == "ranking":
                    result, profilers = worker.run_ranking(profile=bool(profile))
                elif task == "interactive":
                    result, profilers = worker.run_interactive(profile=profile, db_backend=db_backend)
                elif task == "fairness":
                    result, profilers = worker.run_fairness(profile=bool(profile), db_backend=db_backend)
                elif task == "issues":
                    result, profilers = worker.run_issues(profile=bool(profile))
                elif task == "thousand_line_check":
                    result, profilers = worker.run_thousand_line_check(profile=bool(profile), db_backend=db_backend)
                else:
                    raise RuntimeError(f"unknown temporary paired timing task: {task}")
                payload = {
                    "ok": True,
                    "result": None if warmup else result,
                    "profiles": [] if warmup else _profile_reports(profilers, root_str, temp_root),
                }
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                payload = {
                    "ok": False,
                    "error": _sanitize_text(f"{type(exc).__name__}: {exc}", root_str, temp_root),
                }
            protocol_out.write(json.dumps(payload, sort_keys=True) + "\n")
            protocol_out.flush()
    finally:
        try:
            stack.close()
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)
            try:
                protocol_out.write(json.dumps({"event": "bye", "side": args.side}) + "\n")
                protocol_out.flush()
            except OSError:
                pass
            protocol_out.close()


if __name__ == "__main__":
    main()
'''


def _write_worker_script(directory):
    path = Path(directory) / "_paired_worker_tmp.py"
    path.write_text(_WORKER_SCRIPT, encoding="utf-8")
    return path


class _PersistentWorker:
    """Manages one persistent Python worker subprocess communicating via JSON lines."""

    def __init__(self, side, root, worker_script, log_dir):
        self.side = side
        self.root = Path(root)
        self._stderr_path = Path(log_dir) / f"worker_{side.lower()}.stderr.log"
        self._stderr_file = open(self._stderr_path, "w+", encoding="utf-8")
        environment = _safe_environment()
        environment["PYTHONPATH"] = str(self.root)
        self._process = subprocess.Popen(
            [sys.executable, str(worker_script), "--side", side, "--root", str(self.root)],
            cwd=self.root,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_file,
            text=True,
            bufsize=1,
        )
        self._closed = False
        self._wait_ready()

    def _stderr_tail(self):
        try:
            self._stderr_file.flush()
            text = self._stderr_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        tail = text[-1200:].strip()
        tail = tail.replace(str(self.root), "<paired-tree>")
        tail = tail.replace(str(self.root.resolve()), "<paired-tree>")
        pg_url = os.environ.get("TEST_POSTGRES_URL")
        if pg_url:
            tail = tail.replace(pg_url, "<postgres-url>")
        return tail

    def _wait_ready(self):
        line = self._process.stdout.readline()
        if not line:
            code = self._process.wait(timeout=10)
            tail = self._stderr_tail()
            raise RuntimeError(f"persistent worker {self.side} exited before ready (code={code}): {tail}")
        message = json.loads(line)
        if message.get("event") != "ready":
            raise RuntimeError(f"persistent worker {self.side} sent unexpected handshake: {message}")

    def run(self, task, *, warmup=False, profile=False, db_backend="pg", emit=None):
        request = {
            "cmd": "run",
            "task": task,
            "warmup": warmup,
            "profile": profile,
            "db_backend": db_backend,
        }
        self._process.stdin.write(json.dumps(request) + "\n")
        self._process.stdin.flush()
        line = self._process.stdout.readline()
        if not line:
            code = self._process.wait(timeout=10)
            tail = self._stderr_tail()
            raise RuntimeError(
                f"persistent worker {self.side} crashed during {task} (code={code}): {tail}"
            )
        reply = json.loads(line)
        if not reply.get("ok"):
            raise RuntimeError(f"persistent worker {self.side} failed during {task}: {reply.get('error')}")
        profiles = reply.get("profiles") or []
        if emit is not None:
            for item in profiles:
                emit(f"cProfile Side {self.side} {item['task']} {item['sort']}")
                for report_line in item["report"].splitlines():
                    emit(report_line)
        return reply.get("result"), profiles

    def release(self, task):
        if self._closed or self._process.poll() is not None:
            return
        self._process.stdin.write(json.dumps({"cmd": "release", "task": task}) + "\n")
        self._process.stdin.flush()
        self._process.stdout.readline()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._process.poll() is None:
                try:
                    self._process.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
                    self._process.stdin.flush()
                    self._process.stdin.close()
                except OSError:
                    pass
                try:
                    self._process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    self._process.terminate()
                    try:
                        self._process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        self._process.kill()
                        self._process.wait(timeout=5)
        finally:
            for stream in (self._process.stdin, self._process.stdout, self._stderr_file):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass


def _calibrate(label, emit):
    cpu_values, wall_values = [], []
    from scripts import machine_speed
    for _ in range(5):
        started = time.perf_counter()
        cpu_values.append(machine_speed.fixed_work())
        wall_values.append(time.perf_counter() - started)
    emit(f"calibration {label} machine_speed.fixed_work() x5 "
         f"cpu_min={min(cpu_values):.3f} cpu_median={statistics.median(cpu_values):.3f} "
         f"wall_min={min(wall_values):.3f} wall_median={statistics.median(wall_values):.3f}")


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else math.inf


def _summarize(task, records, started, emit, comparison="B"):
    ratios = [_ratio(record[comparison]["cpu"], record["A"]["cpu"]) for record in records]
    median_ratio = statistics.median(ratios)
    emit(f"task {task} summary median_cpu_ratio={median_ratio:.4f} "
         f"ratios={[round(value, 4) for value in ratios]} "
         f"median_A_cpu={statistics.median(record['A']['cpu'] for record in records):.4f} "
         f"median_{comparison}_cpu={statistics.median(record[comparison]['cpu'] for record in records):.4f} "
         f"A_sql={[record['A']['sql'] for record in records]} "
         f"{comparison}_sql={[record[comparison]['sql'] for record in records]} "
         f"verdict={'same as v0.1.5' if median_ratio <= 1.10 else 'worse'}")
    emit(f"task {task} elapsed_seconds={time.perf_counter() - started:.1f}")
    return median_ratio


def _flush_report(report_lines):
    if not report_lines:
        return
    report_text = "\n".join(report_lines)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as handle:
                handle.write("\n## v0.1.6 Paired Timings Report\n\n```text\n")
                handle.write(report_text)
                handle.write("\n```\n")
        except OSError:
            pass
    warnings.warn("\n=== PAIRED TIMINGS REPORT ===\n" + report_text, UserWarning, stacklevel=2)


@pytest.mark.postgres
@pytest.mark.timeout(1200)
def test_v016_paired_timings_one_runner(capsys):
    """Run the requested five-pair alternating comparison on persistent side workers."""
    report_lines = []

    def emit(message):
        report_lines.append(message)
        print(message, file=sys.__stdout__, flush=True)

    try:
        with capsys.disabled():
            fetched = subprocess.run(["git", "fetch", "--no-tags", "--depth=1", "origin", "main"],
                                     cwd=Path.cwd(), env=_safe_environment(),
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            if fetched.returncode:
                raise RuntimeError("git fetch origin main failed")
            main_sha = subprocess.check_output(["git", "rev-parse", "origin/main"], cwd=Path.cwd(),
                                               env=_safe_environment(), text=True).strip()
            emit(f"origin/main={main_sha} side_a={SIDE_A_SHA} side_b={SIDE_B_SHA} side_c={SIDE_C_SHA}")

            with tempfile.TemporaryDirectory(prefix="paired-timings-") as temporary:
                roots = _unpack_sources(temporary)
                worker_script = _write_worker_script(temporary)
                _calibrate("start", emit)
                started = time.perf_counter()
                pair_order_ab = (("A", "B"), ("B", "A"), ("A", "B"), ("B", "A"), ("A", "B"))
                pair_order_ac = (("A", "C"), ("C", "A"), ("A", "C"), ("C", "A"), ("A", "C"))

                with ExitStack() as worker_stack:
                    workers = {
                        "A": _PersistentWorker("A", roots["a"], worker_script, temporary),
                        "B": _PersistentWorker("B", roots["b"], worker_script, temporary),
                    }
                    worker_stack.callback(workers["A"].close)
                    worker_stack.callback(workers["B"].close)

                    def run_task(name, child_task, sides=("A", "B"), orders=pair_order_ab, release_after=True):
                        comparison = sides[1]
                        for side in sides:
                            emit(f"warmup task {name} {side}")
                            workers[side].run(child_task, warmup=True, emit=emit)
                        task_records = []
                        for pair, order in enumerate(orders, 1):
                            values = {side: workers[side].run(child_task, emit=emit)[0] for side in order}
                            task_records.append(values)
                            emit(f"pair {pair} order={' '.join(order)} task={name} "
                                 f"A_cpu_s={values['A']['cpu']:.4f} {comparison}_cpu_s={values[comparison]['cpu']:.4f} "
                                 f"cpu_ratio ({comparison}/A)={_ratio(values[comparison]['cpu'], values['A']['cpu']):.4f} "
                                 f"A_wall_s={values['A']['wall']:.4f} {comparison}_wall_s={values[comparison]['wall']:.4f} "
                                 f"A_sql={values['A']['sql']} {comparison}_sql={values[comparison]['sql']}")
                        ratio = _summarize(name, task_records, started, emit, comparison)
                        if ratio > 1.10:
                            emit(f"cProfile Side {comparison} task={name}")
                            workers[comparison].run(child_task, profile=True, emit=emit)
                        if release_after:
                            for side in sides:
                                workers[side].release(child_task)
                        return task_records

                    # 1. ranking (A vs B)
                    run_task("ranking", "ranking")

                    # 2. preview & add (A vs B on PG 17)
                    emit("warmup task preview and add A")
                    workers["A"].run("interactive", warmup=True, emit=emit)
                    emit("warmup task preview and add B")
                    workers["B"].run("interactive", warmup=True, emit=emit)
                    interactive_records = {"preview": [], "add": []}
                    for pair, order in enumerate(pair_order_ab, 1):
                        values = {side: workers[side].run("interactive", emit=emit)[0] for side in order}
                        for label in ("preview", "add"):
                            task_values = {side: values[side][label] for side in ("A", "B")}
                            interactive_records[label].append(task_values)
                            emit(f"pair {pair} order={' '.join(order)} task={label} "
                                 f"A_cpu_s={task_values['A']['cpu']:.4f} B_cpu_s={task_values['B']['cpu']:.4f} "
                                 f"cpu_ratio (B/A)={_ratio(task_values['B']['cpu'], task_values['A']['cpu']):.4f} "
                                 f"A_wall_s={task_values['A']['wall']:.4f} B_wall_s={task_values['B']['wall']:.4f} "
                                 f"A_sql={task_values['A']['sql']} B_sql={task_values['B']['sql']}")
                    slow_interactive = []
                    for label in ("preview", "add"):
                        ratio = _summarize(label, interactive_records[label], started, emit)
                        if ratio > 1.10:
                            slow_interactive.append(label)
                    if slow_interactive:
                        emit(f"cProfile Side B tasks={','.join(slow_interactive)}")
                        workers["B"].run("interactive", profile=slow_interactive, emit=emit)

                    # 3. 500 issues (A vs B)
                    run_task("500 issues", "issues")

                    # 4. person fairness (A vs B on PG 17)
                    run_task("person fairness", "fairness")

                    # 5. thousand-line rule check (A vs B on PG 17); retain A's cached RC12 harness for A vs C
                    run_task("thousand-line rule check (A vs B: v0.1.5 vs c3cf4201a4)", "thousand_line_check",
                             sides=("A", "B"), orders=pair_order_ab, release_after=False)
                    workers["B"].close()

                    # 6. thousand-line rule check (A vs C on PG 17)
                    workers["C"] = _PersistentWorker("C", roots["c"], worker_script, temporary)
                    worker_stack.callback(workers["C"].close)
                    run_task("thousand-line rule check (A vs C: v0.1.5 vs 0effde35dc)", "thousand_line_check",
                             sides=("A", "C"), orders=pair_order_ac, release_after=True)

                _calibrate("end", emit)
    finally:
        _flush_report(report_lines)
