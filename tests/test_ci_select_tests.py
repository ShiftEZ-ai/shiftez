"""A pull request runs the invariant guards, the tests it changes and the tests closest to its changed code."""
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

from scripts import ci_select_tests, ci_test_history
from scripts.ci_select_tests import Repository, invariant_guards, select

ROOT = Path(__file__).resolve().parents[1]
ALWAYS = {f"tests/test_{name}.py" for name in (
    "mandatory_safety_rules", "postgres_markers", "mandatory_duty_runs", "golden_coverage", "tenancy_ownership",
    "web_design", "version", "no_control_characters")}
SOLVER = {"tests/test_cp_sat_generation.py", "tests/test_golden_scenarios.py"}
ISOLATION, DATA_SAFETY = "tests/test_organisation_isolation.py", "tests/test_data_safety.py"
HEAVY = SOLVER | {ISOLATION, DATA_SAFETY}
# These check every test file, so a pull request that changes only tests can break them.
TEST_TREE = {f"tests/test_{name}.py" for name in (
    "timing_guard", "cpu_budget", "clock_guard", "route_handlers", "route_json", "wait_triggers")}
WEB_TREE = {"tests/test_web_ssot_guards.py", "tests/test_web_preloads.py"}  # The client and the browser tests.
SMOKE = "tests/test_browser_schedule_smoke.py"
BUDGET = 16 * 60 * 4


@pytest.fixture(scope="module")
def repository():
    return Repository()


@pytest.fixture(scope="module")
def seed():
    return ci_test_history.load(ci_test_history.SEED)


@pytest.fixture
def small(tmp_path):
    """A synthetic checkout: test_direct imports the service, test_far reaches it through the app."""
    files = {
        "apps/api/service.py": "", "apps/api/app.py": "from .service import (\n    run,  # the entry point\n)\n",
        "tests/conftest.py": "from apps.api import app\n",
        "tests/test_guard.py": "import pytest\npytestmark = pytest.mark.invariant\n",
        "tests/test_heavy.py": "import pytest\npytestmark = pytest.mark.invariant(guards=('apps/api/service.py',))\n",
        "tests/test_direct.py": "def test_a():\n    from apps.api.service import run\n",
        "tests/test_far.py": "import apps.api.app\n", "tests/test_unrelated.py": "import json\n",
        "tests/test_browser_page.py": "", "tests/test_client.py": "",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    return Repository(tmp_path)


def history(sources=None, seconds=1, files=()):
    return {"files": {path: {"seconds": seconds, "unit": 0} for path in files}, "sources": sources or {}}


def test_invariant_guards_are_found_by_marker(repository):
    guards = {path: found for path in repository.tests if (found := invariant_guards(repository.text[path])) is not None}
    assert {path for path, found in guards.items() if not found} == ALWAYS
    assert {path for path, found in guards.items() if found} == HEAVY | TEST_TREE | WEB_TREE | {SMOKE}
    for found in filter(None, guards.values()):
        for prefix in found:
            assert any(ROOT.glob(prefix.rstrip("/") + "*")), f"{prefix} guards nothing"


@pytest.mark.parametrize("source,expected", [
    ("", None),
    ("pytestmark = pytest.mark.invariant", ()),
    ("pytestmark = [pytest.mark.unit, pytest.mark.invariant]", ()),
    ("@pytest.mark.invariant\ndef test_a(): pass", ()),
    ("pytestmark = pytest.mark.invariant(guards=('a/', 'b.py'))", ("a/", "b.py")),
    ("pytestmark = pytest.mark.invariant(guards=PATHS)", ()),
    ("pytestmark = pytest.mark.invariant(guards='a/')", ()),
    ("pytestmark = pytest.mark.invariant(guards=('a/',))\n@pytest.mark.invariant\ndef test_a(): pass", ()),
])
def test_an_unreadable_guard_list_always_runs_in_full(source, expected):
    assert invariant_guards(source) == expected


@pytest.mark.parametrize("changed,escalated", [
    ("README.md", set()),
    ("apps/api/commands.py", set()),
    ("migrations/env.py", {ISOLATION, DATA_SAFETY}),
    ("apps/api/auth.py", {ISOLATION, DATA_SAFETY}),
    ("apps/api/services/test_classification.py", {ISOLATION, DATA_SAFETY}),
    ("apps/api/services/access.py", {ISOLATION}),
    ("packages/domain/cp_sat.py", SOLVER),
    ("packages/contracts/schemas.py", SOLVER),
    ("packages/contracts/tenancy.py", HEAVY),
    ("tests/conftest.py", HEAVY),
    ("requirements/test.lock", HEAVY),
])
@pytest.mark.parametrize("warm", [False, True])
def test_heavy_guards_escalate_for_the_code_they_protect(repository, seed, changed, escalated, warm):
    known = {**seed, "sources": {"apps/api/main.py": ["tests/test_about.py"]}} if warm else seed
    # No budget: the escalation must not depend on how much room is left.
    chosen = select([changed], repository, known, budget=0)
    assert {path for path in HEAVY if chosen[path] == "full"} == escalated
    assert all(chosen[path] == "full" for path in ALWAYS)
    assert HEAVY <= chosen.keys()


@pytest.mark.parametrize("changed,escalated", [
    ("tests/test_about.py", TEST_TREE),
    ("tests/test_browser_segmented.py", TEST_TREE | WEB_TREE),
    ("tests/clock_support.py", TEST_TREE),
    ("apps/web/src/app.ts", WEB_TREE | {SMOKE, "tests/test_clock_guard.py"}),
    ("apps/web/public/assets/app.css", WEB_TREE | {SMOKE, "tests/test_clock_guard.py"}),
    ("packages/domain/quotas.py", {"tests/test_clock_guard.py"}),
    ("README.md", set()),
])
def test_tree_wide_guards_and_the_browser_smoke_run_for_what_they_check(repository, seed, changed, escalated):
    chosen = select([changed], repository, seed, budget=0)
    assert {path for path in TEST_TREE | WEB_TREE | {SMOKE} if chosen.get(path) == "full"} == escalated
    # A browser file has no unit layer: planning it as one would start a browser for no test.
    assert chosen.get(SMOKE) in ("full", None)


def test_every_guard_that_scans_the_test_tree_is_an_invariant(repository):
    scan = re.compile(r"""(?:Path\(__file__\)\.parent|\(ROOT / ['"]tests['"]\)|Path\(['"]tests['"]\)|\btests)\.r?glob\(""")
    scanners = {path for path in repository.tests if scan.search(repository.text[path])}
    assert TEST_TREE - {"tests/test_clock_guard.py"} <= scanners
    # Slow on purpose: they start pytest or plan the whole suite. conftest.py already marks every browser file.
    left_to_main = {"tests/test_collection_markers.py", "tests/test_ci_shard_tests.py"}
    missing = {path for path in scanners - left_to_main if invariant_guards(repository.text[path]) is None}
    assert not missing, f"Mark these with pytest.mark.invariant(guards=('tests/',)): {missing}"


@pytest.mark.parametrize("changed,caller", [
    ("apps/api/commands.py", "tests/test_bulk_command_permissions.py"),
    ("apps/api/services/notifications.py", "tests/test_inbox_ack_all.py"),  # Three imports away.
])
def test_indirect_callers_are_selected_within_the_budget(repository, seed, changed, caller):
    chosen = select([changed], repository, seed, BUDGET, edited=repository.text[changed])
    assert chosen[caller] == "full"
    cost = lambda path: seed["files"].get(path, {}).get("seconds", 60)
    spent = sum(seed["files"][path].get("unit", 0) if depth == "unit" else cost(path) for path, depth in chosen.items())
    assert spent < 1.1 * BUDGET
    assert 0 < sum(map(cost, browser_tests(chosen))) <= 1.1 * BUDGET * ci_select_tests.BROWSER_SHARE


def test_import_graph_resolves_relative_nested_and_removed_modules(small, tmp_path):
    assert small.imports["apps/api/app.py"] == {"apps/api/service.py"}
    # Every test loads conftest, so reaching a test through it says nothing.
    assert small.distances(["apps/api/service.py"]) == {
        "apps/api/service.py": 0, "apps/api/app.py": 1, "tests/test_direct.py": 1, "tests/test_far.py": 2}
    (tmp_path / "apps/api/service.py").unlink()
    removed = Repository(tmp_path, removed=["apps/api/service.py"])
    assert removed.distances(["apps/api/service.py"]) == small.distances(["apps/api/service.py"])


def test_closest_tests_come_first_and_unrelated_ones_never(small):
    changed = ["apps/api/service.py"]
    guards = {"tests/test_guard.py": "full", "tests/test_heavy.py": "full"}
    known = history(files=small.tests)
    assert select(changed, small, known, budget=10) == {**guards, "tests/test_direct.py": "full", "tests/test_far.py": "full"}
    assert select(changed, small, known, budget=3) == {**guards, "tests/test_direct.py": "full"}


def test_recorded_use_selects_callers_that_no_import_shows(small):
    known = history({"apps/api/service.py": ["tests/test_client.py"], "apps/api/app.py": ["tests/test_client.py"]}, files=small.tests)
    assert select(["apps/api/service.py"], small, known, budget=10)["tests/test_client.py"] == "full"


def test_changed_tests_always_run_and_deleted_tests_never(small):
    chosen = select(["tests/test_unrelated.py", "tests/test_browser_page.py", "tests/test_deleted.py"], small, history(), budget=0)
    assert chosen["tests/test_unrelated.py"] == chosen["tests/test_browser_page.py"] == "full"
    assert "tests/test_deleted.py" not in chosen


def add(repository, texts):
    """Add synthetic test files to a checkout."""
    for path, text in texts.items():
        repository.tests.append(path)
        repository.text[path] = text
        repository.imports[path] = repository.resolve(path)
        for target in repository.imports[path]:
            repository.importers[target].add(path)


@pytest.fixture
def pages(small):
    """Twenty browser tests that all load every web module, as the preloaded page does. Test 7 names a drawn class."""
    add(small, {f"tests/test_browser_{number}.py": f"page.locator('.shared-view .part-{number}')" for number in range(20)})
    browser = [path for path in small.tests if "browser" in path]
    sources = dict.fromkeys(("apps/web/src/week.ts", "apps/web/public/assets/app.css"), browser)
    return small, history(sources, files=small.tests)


def browser_tests(chosen):
    return {path for path in chosen if ci_select_tests.is_browser(path)}


@pytest.mark.parametrize("source", ["apps/web/src/week.ts", "apps/web/public/assets/app.css"])
def test_a_web_change_selects_the_browser_tests_that_name_what_it_changes(pages, source):
    repository, known = pages
    edited = "box.append(el('b', {class: 'shared-view part-7'}))"
    assert browser_tests(select([source], repository, known, 100, edited)) == {"tests/test_browser_7.py"}
    # Loading a module that every page preloads, or sharing a word that every test has, is no sign of a relation.
    assert browser_tests(select([source], repository, known, 100, "shared-view")) == set()


def test_a_web_file_that_few_pages_load_selects_them(pages):
    repository, known = pages
    known["sources"]["apps/web/src/lazy.ts"] = ["tests/test_browser_3.py"]
    assert browser_tests(select(["apps/web/src/lazy.ts"], repository, known, 100)) == {"tests/test_browser_3.py"}


def test_related_browser_tests_stay_within_their_share(pages):
    repository, known = pages
    edited = " ".join(f"part-{number}" for number in range(20))
    count = lambda source, budget=16: len(browser_tests(select([source], repository, known, budget, edited)))
    assert count("apps/web/src/week.ts") == 16 * ci_select_tests.WEB_SHARE == 6
    assert count("apps/api/service.py") == count("migrations/versions/0001_a.py") == 16 * ci_select_tests.BROWSER_SHARE == 2
    assert count("README.md") == count("scripts/tool.py") == 0


def test_a_slow_direct_test_is_not_crowded_out_by_cheap_users_of_a_hub(small, tmp_path):
    for name in ("models", "capture"):
        (tmp_path / f"apps/api/{name}.py").write_text("", encoding="utf-8")
    repository = Repository(tmp_path)
    add(repository, {f"tests/test_hub_{number}.py": "from apps.api import models\n" for number in range(30)}
        | {"tests/test_slow.py": "from apps.api import models, capture\n"})
    known = history(files=repository.tests)
    known["files"]["tests/test_slow.py"]["seconds"] = 20
    chosen = select(["apps/api/models.py", "apps/api/capture.py"], repository, known, budget=25)
    assert chosen["tests/test_slow.py"] == "full"
    # What is left still goes to the others.
    assert sum(path.startswith("tests/test_hub_") for path in chosen) == 4


def test_a_change_whose_guards_use_the_whole_budget_still_runs_related_tests(pages):
    repository, known = pages
    known["files"]["tests/test_heavy.py"]["seconds"] = 1000
    chosen = select(["apps/api/service.py"], repository, known, budget=16, edited="part-7")
    assert {"tests/test_direct.py", "tests/test_browser_7.py"} <= chosen.keys()
    assert sum(known["files"][path]["seconds"] for path in chosen) <= 1001 + 16 * (
        ci_select_tests.BROWSER_SHARE + ci_select_tests.PYTHON_SHARE)


def test_a_checkout_without_invariant_tests_is_refused(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text("", encoding="utf-8")
    with pytest.raises(SystemExit, match="No invariant tests"):
        select(["README.md"], Repository(tmp_path), history(), budget=10)


def test_recorded_needs_apply_until_the_test_changes(small):
    path = "tests/test_direct.py"
    record = {"signature": small.signature(path), "postgres": True, "web": False}
    assert small.needs({"files": {path: record}})(path) == (True, False)
    assert small.needs({"files": {path: {**record, "signature": "old"}}})(path) == (True, False)
    small.text["tests/test_unrelated.py"] = "def test_a(pg): pass\n"
    assert small.needs({"files": {}})("tests/test_unrelated.py") == (True, True)


@pytest.mark.parametrize("path", ["tests/test_web_tdz_guard.py", "tests/test_web_service_worker.py",
                                  "tests/test_compiled_client.py", "tests/test_web_design.py"])
def test_a_recorded_run_never_drops_the_web_build_node_reads_outside_python(repository, path):
    # Node reads the compiled client in its own process, where the recorder cannot see it.
    record = {"seconds": 1, "signature": repository.signature(path), "postgres": False, "web": False}
    assert repository.needs({"files": {path: record}})(path) == (False, True)


def test_every_client_module_test_keeps_the_web_build(repository):
    users = [path for path in repository.tests if "client_modules" in repository.text[path]]
    assert len(users) > 100
    history = {"files": {path: {"seconds": 1, "signature": repository.signature(path), "web": False} for path in users}}
    needs = repository.needs(history)
    assert all(needs(path)[1] for path in users)


def git(root, *arguments):
    return subprocess.run(["git", "-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.test", *arguments],
                          cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize("merged", [True, False])
def test_shallow_checkout_finds_the_pull_request_changes(tmp_path, monkeypatch, merged):
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    for number in range(4):
        git(origin, "commit", "-q", "--allow-empty", "-m", f"base {number}")
    fork = git(origin, "rev-parse", "HEAD")
    git(origin, "checkout", "-q", "-b", "topic")
    (origin / "feature.py").write_text("", encoding="utf-8")
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "topic")
    git(origin, "commit", "-q", "--allow-empty", "-m", "more")
    git(origin, "checkout", "-q", "main")
    (origin / "landed.py").write_text("", encoding="utf-8")
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "landed later")
    expected = git(origin, "rev-parse", "main") if merged else fork
    git(origin, "checkout", "-q", "topic")
    if merged:
        git(origin, "checkout", "-q", "-b", "pull", "main")
        git(origin, "merge", "-q", "--no-ff", "-m", "merge", "topic")
    git(tmp_path, "clone", "-q", "--depth=2", "--single-branch", "--branch", "pull" if merged else "topic", origin.as_uri(), "clone")
    monkeypatch.setattr(ci_select_tests, "ROOT", clone)
    monkeypatch.setenv("BASE_REF", "main")
    base = ci_select_tests.prepare_base("main")
    assert base == expected == git(clone, "merge-base", "HEAD", "origin/main")
    assert git(clone, "diff", "--name-only", base, "HEAD") == "feature.py"


def test_changed_lines_are_the_edited_code_outside_the_tests(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    for folder in ("apps/web", "tests"):
        (tmp_path / folder).mkdir(parents=True)
    files = {"apps/web/app.css": ".kept {}\n.before {}\n", "apps/web/notes.md": "", "tests/test_a.py": ""}
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    for name in files:
        (tmp_path / name).write_text(".kept {}\n.after {}\n", encoding="utf-8")
    git(tmp_path, "commit", "-q", "-am", "edit")
    monkeypatch.setattr(ci_select_tests, "ROOT", tmp_path)
    assert ci_select_tests.changed_lines(base) == ".before {}\n.after {}"


def test_workflow_gates_every_job_with_pinned_actions():
    source = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(source)
    jobs = workflow["jobs"]
    assert set(jobs["ci-gate"]["needs"]) == {"static", "plan", "tests", "browser"}
    assert workflow["permissions"] == {"contents": "read"}
    # PyYAML reads the "on" key as True. Pushes verify main and hotfix branches, and are never cancelled.
    assert workflow[True]["push"]["branches"] == ["main", "release/*"]
    assert workflow["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert "format('ci-push-{0}', github.ref_name)" in workflow["concurrency"]["group"]
    assert {job["runs-on"] for job in jobs.values()} == {"ubuntu-24.04"}
    # The organisation allows only GitHub's own actions (and a few named others), so a third-party action fails the
    # whole run before any job starts. uv is installed from its hash-pinned lock instead.
    assert all(re.fullmatch(r"actions/[\w./-]+@[0-9a-f]{40}", use) for use in re.findall(r"uses: (\S+)", source))
    # The browser job shares the test job's steps, so its install is the same script.
    installs = {step["run"] for job in jobs.values() for step in job.get("steps", [])
                if "uv pip install" in step.get("run", "")}
    uv = "pip install --require-hashes --only-binary=:all: -r requirements/uv-tool.lock"
    assert len(installs) == 2 and all(uv in run for run in installs)


def gate_passes(event, *results):
    """Run the real ci-gate script the way GitHub does, with bash -e."""
    step, = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["ci-gate"]["steps"]
    names = ("EVENT_NAME", "STATIC_RESULT", "PLAN_RESULT", "TESTS_RESULT", "BROWSER_RESULT", "BROWSER_SHARDS")
    assert set(step["env"]) == set(names) and step["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    return subprocess.run(["bash", "-e", "-c", step["run"]], env=dict(zip(names, (event, *results), strict=True)),
                          capture_output=True).returncode == 0


@pytest.mark.parametrize("event", ["pull_request", "push", "schedule", "workflow_dispatch"])
@pytest.mark.parametrize("results,passes", [
    (("success", "success", "success", "success", '[{"shard":1}]'), True),
    (("success", "success", "success", "skipped", "[]"), "pull_request"),
    (("success", "success", "success", "skipped", '[{"shard":1}]'), False),
    (("success", "success", "success", "success", "[]"), False),
    (("success", "failure", "skipped", "skipped", ""), False),
    (("success", "success", "skipped", "success", '[{"shard":1}]'), False),
    (("success", "success", "failure", "success", '[{"shard":1}]'), False),
    (("failure", "success", "success", "success", '[{"shard":1}]'), False),
    (("success", "success", "success", "failure", '[{"shard":1}]'), False),
    (("success", "success", "success", "cancelled", "[]"), False),
])
def test_gate_accepts_an_empty_browser_plan_only_for_a_pull_request(event, results, passes):
    assert gate_passes(event, *results) == (passes is True or passes == event)


def test_a_markdown_only_plan_passes_the_gate_only_for_a_pull_request(tmp_path):
    output = tmp_path / "output"
    subprocess.run([sys.executable, "-m", "scripts.ci_select_tests", "--changed", "DELIVERY.md",
                    "--history", str(tmp_path / "history.json"), "--plan", str(tmp_path / "plan.json")],
                   cwd=ROOT, env={**os.environ, "EVENT_NAME": "pull_request", "GITHUB_OUTPUT": str(output)}, check=True)
    planned = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert planned["browser"] == "[]" and planned["tests"] != "[]"
    for event in ("pull_request", "push", "schedule", "workflow_dispatch"):
        passed = gate_passes(event, "success", "success", "success", "skipped", planned["browser"])
        assert passed == (event == "pull_request"), event


def test_red_main_guard_runs_only_after_the_gate_fails_on_main():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    guard = jobs["red-main-guard"]
    # A cancelled run also fails ci-gate, so the guard uses !cancelled() rather than always().
    assert guard["if"] == ("${{ !cancelled() && github.event_name == 'push' && github.ref == 'refs/heads/main' "
                           "&& needs.ci-gate.result == 'failure' }}")
    assert set(guard["needs"]) == {"plan", "static", "tests", "browser", "ci-gate"}
    assert not [name for name, job in jobs.items() if "red-main-guard" in job.get("needs", [])]
    assert guard["permissions"] == {"contents": "write", "pull-requests": "write", "issues": "write"}
    assert not [name for name, job in jobs.items() if name != "red-main-guard" and "permissions" in job]
    # The write token reaches only the steps that call GitHub, never the retried tests.
    assert guard["steps"][0]["with"] == {"fetch-depth": 0, "persist-credentials": False}
    assert [step["name"] for step in guard["steps"] if "GH_TOKEN" in step.get("env", {})] == [
        "List open pull requests and issues", "Open the revert pull request or the alert"]


def test_workflow_scripts_never_interpolate_expressions():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    scripts = [step["run"] for job in jobs.values() for step in job["steps"] if "run" in step]
    assert scripts and not [script for script in scripts if "${{" in script]


@pytest.mark.parametrize("job", ["tests", "browser"])
def test_only_failed_main_shards_upload_their_failed_tests(job):
    steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"][job]["steps"]
    main_push = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    run, = [step for step in steps if step.get("name") == "Run shard"]
    assert run["env"]["CI_FAILED_NODEIDS"] == (
        "${{ " + main_push + " && format('{0}/failed-nodeids.txt', runner.temp) || '' }}")
    note, upload = steps[steps.index(run) + 1:][:2]
    assert note["if"] == upload["if"] == f"failure() && {main_push}"
    assert upload["with"]["name"] == "failed-nodeids-${{ github.job }}-${{ matrix.shard }}"
    assert upload["with"]["retention-days"] == 3
