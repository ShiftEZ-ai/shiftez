"""Pipeline regression: environments may disclose names, never destination URLs."""
import base64
import gzip
import hashlib
from io import BytesIO
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pytest
import yaml

HELPERS = Path(__file__).resolve().parents[1] / ".github/scripts"
if not HELPERS.is_dir():
    HELPERS = Path(__file__).resolve().parent
sys.path.insert(0, str(HELPERS))
import image_promotion
import job_pool
import workflow_privacy

SHELL = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")


def required_scopes(documents):
    """The strongest level each scope reaches in any job, as a caller must grant it to a called workflow."""
    rank = {"none": 0, "read": 1, "write": 2}
    scopes = {}
    for doc in documents:
        for job in doc["jobs"].values():
            for scope, level in job.get("permissions", doc.get("permissions", {})).items():
                if rank[level] > rank.get(scopes.get(scope), -1):
                    scopes[scope] = level
    return scopes


def test_required_scopes_keep_the_strongest_level():
    first = {"permissions": {"contents": "read"}, "jobs": {
        "writer": {"permissions": {"issues": "write", "actions": "read"}},
        "reader": {"permissions": {"issues": "read", "actions": "none"}},
        "default": {}}}
    second = {"jobs": {"later": {"permissions": {"issues": "read", "pull-requests": "read"}}}}
    assert required_scopes([first, second]) == {
        "issues": "write", "actions": "read", "contents": "read", "pull-requests": "read"}


class WorkflowPrivacyTests(unittest.TestCase):
    def test_pr1_workflows_use_read_only_guard_events(self):
        root=HELPERS if (HELPERS/'ci.yml').is_file() else HELPERS.parent/'workflows'
        for name in ('ci.yml','ci-tests.yml','working-policy.yml'):
            text=(root/name).read_text()
            self.assertNotIn('pull_request_target',text)
        guard=yaml.load((root/'working-policy.yml').read_text(),Loader=yaml.BaseLoader)
        self.assertEqual(set(guard['on']),{'pull_request'})
        self.assertEqual(guard['permissions'],{'contents':'read'})
        steps = guard['jobs']['policy']['steps']
        bootstrap = next(index for index, step in enumerate(steps) if step.get('id') == 'bootstrap')
        checkout, = [step for step in steps[:bootstrap] if step.get('uses', '').startswith('actions/checkout@')
                     and not step['with'].get('path')]
        self.assertNotIn('if', checkout)
        self.assertEqual(checkout['with']['ref'],'refs/heads/${{ github.event.repository.default_branch }}')
        self.assertEqual(checkout['with']['persist-credentials'],'false')

    def test_all_workflows_match_privacy_policy(self):
        root = HELPERS if (HELPERS / "ci.yml").is_file() else HELPERS.parent / "workflows"
        for path in sorted([*root.glob("*.yml"), *root.glob("*.yaml")]):
            with self.subTest(workflow=path.name):
                workflow_privacy.check(path.read_text(encoding="utf-8"), ".github/workflows/" + path.name)

    def test_review_verdict_uses_read_only_permissions_and_protected_controls(self):
        root = HELPERS if (HELPERS / "ci.yml").is_file() else HELPERS.parent / "workflows"
        jobs = workflow_privacy.load((root / "ci.yml").read_text(encoding="utf-8"))["jobs"]
        gate = jobs["ci-gate"]
        self.assertEqual(gate["permissions"], {
            "actions": "read", "contents": "read", "pull-requests": "read", "issues": "read",
        })
        for job in jobs.values():
            if job is not gate:
                self.assertTrue({"issues", "statuses"}.isdisjoint(job.get("permissions", {})))
        review, = [s for s in gate["steps"] if s.get("name") == "Verify independent critical review verdict"]
        self.assertEqual(review["env"], {"GITHUB_TOKEN": "${{ github.token }}"})
        protected_command = (
            '/opt/ci/venv/bin/python -I .trusted-verdict/.github/scripts/review_verdict.py '
            '--fetch-event "$GITHUB_EVENT_PATH" --repo candidate'
        )
        self.assertEqual(review["run"].splitlines()[-1], protected_command)
        mock_python = '/opt/ci/venv/bin/python() { printf "%s\n" "$*"; }\n'
        for bootstrap, status in (("false", 0), ("true", 1)):
            with self.subTest(bootstrap=bootstrap):
                result = subprocess.run(
                    [SHELL, "-ec", mock_python + review["run"]], capture_output=True, text=True, timeout=5,
                    env={**os.environ, "TRUSTED_BOOTSTRAP": bootstrap, "GITHUB_EVENT_PATH": "pr-event.json"},
                )
                self.assertEqual(result.returncode, status, result.stderr)
                if status:
                    self.assertEqual(result.stdout.strip(), "Protected review verdict controls are required")
                else:
                    self.assertIn(".trusted-verdict/.github/scripts/review_verdict.py", result.stdout)

    def test_checks_uses_the_pinned_policy_runtime_before_restoring_candidate_tools(self):
        root = HELPERS if (HELPERS / "ci.yml").is_file() else HELPERS.parent / "workflows"
        jobs = workflow_privacy.load((root / "ci.yml").read_text(encoding="utf-8"))["jobs"]
        checks, gate = jobs["checks"], jobs["ci-gate"]
        steps = checks["steps"]
        start = steps[1]
        self.assertEqual(start["id"], "policy-start")
        self.assertEqual(start["if"], "github.event_name == 'pull_request' || "
                         "(github.event_name == 'push' && startsWith(github.ref, 'refs/heads/release/'))")
        self.assertEqual(checks["env"]["CI_CORE_IMAGE"], gate["env"]["CI_CORE_IMAGE"])
        for field in ("env", "run"):
            self.assertEqual(start[field], gate["steps"][1][field])
        runtime, = [s for s in steps if s.get("id") == "policy-python"]
        wait = steps[steps.index(runtime) - 1]
        self.assertEqual(wait["if"], "steps.policy-start.outcome == 'success' && steps.bootstrap.outputs.bootstrap == 'false'")
        self.assertEqual(wait["working-directory"], ".trusted-controls")
        self.assertEqual(wait["run"], next(s["run"] for s in gate["steps"]
                                           if s.get("name") == "Wait for the protected verdict tools"))
        self.assertEqual(runtime["if"], start["if"])
        self.assertEqual(runtime["env"], {"BOOTSTRAP": "${{ steps.bootstrap.outputs.bootstrap }}"})
        self.assertEqual(runtime["run"].splitlines()[:6], [
            'if [ "$BOOTSTRAP" = false ]; then',
            '  test -x /opt/ci/venv/bin/python',
            "  echo 'python=/opt/ci/venv/bin/python' >> \"$GITHUB_OUTPUT\"",
            '  exit 0',
            'fi',
            'test "$BOOTSTRAP" = true',
        ])
        self.assertNotIn("cache", runtime["run"])
        self.assertIn('install_runtime("python", pins["python"]', runtime["run"])
        parser = steps[steps.index(runtime) + 1]
        self.assertEqual(parser["if"], "github.event_name == 'pull_request' && steps.bootstrap.outputs.bootstrap == 'true'")
        self.assertIn("--require-hashes", parser["run"])
        first_cache = next(i for i, s in enumerate(steps) if s.get("uses", "").startswith("actions/cache"))
        for name in ("Enforce working policy before test fan-out", "Plan unit and browser shards by committed duration",
                     "Check text and workflow privacy for the affected unit scope", "Reject environment and status destination URLs"):
            step, = [s for s in steps if s.get("name") == name]
            self.assertLess(steps.index(runtime), steps.index(step))
            self.assertLess(steps.index(step), first_cache)
            self.assertIn("${{ steps.policy-python.outputs.python }}", str(step))
            if "privacy" in name or "destination" in name:
                self.assertTrue(step["run"].startswith('"$POLICY_PYTHON" -I '))

    def test_pr_web_build_moves_off_checks_only_when_browser_inputs_are_unused(self):
        root = HELPERS if (HELPERS / "ci.yml").is_file() else HELPERS.parent / "workflows"
        jobs = workflow_privacy.load((root / "ci.yml").read_text(encoding="utf-8"))["jobs"]
        steps = {step.get("name") or step.get("id"): step for step in jobs["checks"]["steps"]}
        default_pr = ("github.event_name == 'pull_request' "
                      "&& github.event.pull_request.base.ref == github.event.repository.default_branch")
        ordinary_plan = "steps.affected-scope.outputs.scope == ''"
        no_release_reuse = "steps.release-reuse.outputs.run == ''"
        prepare = steps["dependency-cache"]["if"]
        self.assertEqual(prepare, f"{ordinary_plan} && {no_release_reuse} && !({default_pr}"
                         " && steps.plan.outputs.browser_count == '0' && steps.plan.outputs.unit_count != '0')")
        for name in ("Install the committed runtime pins", "Prepare the hash-locked wheel downloads",
                     "Install hash-locked dependencies"):
            with self.subTest(step=name):
                self.assertEqual(steps[name]["if"], prepare)

        privacy = steps["Reject environment and status destination URLs"]
        self.assertEqual(privacy["if"], "github.event_name == 'pull_request' && " + ordinary_plan)
        other = steps["Check workflow privacy outside pull requests"]
        self.assertEqual(other["if"], "github.event_name != 'pull_request' && " + ordinary_plan)
        self.assertIn(".trusted-controls/.github/scripts/workflow_privacy.py", other["run"])
        self.assertEqual(privacy["env"]["POLICY_PYTHON"], "${{ steps.policy-python.outputs.python }}")

        checks_build = steps["Build web assets and compiled client modules"]
        setup_id = steps["Install hash-locked dependencies"]["id"]
        self.assertEqual(checks_build["env"]["DEPENDENCY_SETUP"], f"${{{{ steps.{setup_id}.outcome }}}}")
        self.assertEqual(checks_build["env"]["UNIT_COUNT"], "${{ steps.plan.outputs.unit_count }}")
        script = 'python() { printf "%s\\n" "$*"; }\n' + checks_build["run"]
        for setup, browsers, units, status, commands in (
            ("skipped", "0", "1", 0, []),
            ("skipped", "0", "0", 1, []),
            ("skipped", "0", "", 1, []),
            ("skipped", "1", "1", 1, []),
            ("success", "0", "0", 0, ["scripts/build_web.py", "scripts/compiled_client.py stamp"]),
        ):
            with self.subTest(setup=setup, browser_count=browsers, unit_count=units):
                env = {**os.environ, "DEPENDENCY_SETUP": setup, "BROWSER_COUNT": browsers,
                       "UNIT_COUNT": units, "GITHUB_EVENT_NAME": "pull_request"}
                result = subprocess.run([SHELL, "-ec", script], env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(result.stdout.splitlines(), commands)

        for step in jobs["static"]["steps"]:
            self.assertNotIn("scripts/build_web.py", step.get("run", ""))
            self.assertNotIn("scripts/compiled_client.py stamp", step.get("run", ""))

    def test_only_reviewed_trigger_names_are_accepted_in_each_form(self):
        names = ["push", "pull_request", "merge_group", "schedule", "workflow_dispatch", "workflow_call"]
        for name in names:
            with self.subTest(name=name):
                workflow_privacy.check(f"on: {name}")
        workflow_privacy.check(yaml.safe_dump({"on": names}))
        workflow_privacy.check(yaml.safe_dump({"on": dict.fromkeys(names)}))
        with patch.object(workflow_privacy, "load", return_value={True: dict.fromkeys(names)}):
            workflow_privacy.check("")

    def test_other_trigger_names_are_refused_in_each_form(self):
        for name in ("issues", "discussion_comment", "repository_dispatch", "release", "future_event"):
            for text in (f"on: {name}", f"on: [push, {name}]", f'"on": {{{name}: null}}'):
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, name + " is forbidden"):
                    workflow_privacy.check(text)
            with patch.object(workflow_privacy, "load", return_value={True: [name]}):
                with self.assertRaisesRegex(ValueError, name + " is forbidden"):
                    workflow_privacy.check("")

    def test_nested_trigger_list_entry_is_refused(self):
        with self.assertRaisesRegex(ValueError, "Workflow trigger must be a name"):
            workflow_privacy.check("on: [push, [workflow_call]]")

    def test_pull_request_target_is_refused_in_each_trigger_form(self):
        for text in ("on: pull_request_target", "on: [push, pull_request_target]",
                     '"on": {pull_request_target: {types: [opened]}}'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "pull_request_target is forbidden"):
                workflow_privacy.check(text)
        workflow_privacy.check("on: [push, pull_request, merge_group]")

    def test_workflow_run_and_issue_comment_are_refused_in_each_trigger_form(self):
        for trigger in ("workflow_run", "issue_comment"):
            for text in (f"on: {trigger}", f"on: [push, {trigger}]", f'"on": {{{trigger}: null}}',
                         f"true: [{trigger}]"):
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, trigger + " is forbidden"):
                    workflow_privacy.check(text)
            with patch.object(workflow_privacy, "load", return_value={True: {trigger: None}}):
                with self.assertRaisesRegex(ValueError, trigger + " is forbidden"):
                    workflow_privacy.check("")

    def test_local_and_pinned_actions_are_allowed(self):
        for action in ("./.github/actions/check", "actions/checkout@" + "a" * 40, "actions/cache/restore@" + "b" * 40):
            with self.subTest(action=action):
                workflow_privacy.check(yaml.safe_dump({"jobs": {"checks": {
                    "runs-on": "ubuntu-24.04", "steps": [workflow_privacy.HOSTED_STEP, {"uses": action}]
                }}}))
        workflow_privacy.check("jobs: {test: {uses: ./.github/workflows/ci-tests.yml}}")

    def test_local_uses_cannot_escape_actions_or_call_workflows_as_steps(self):
        for action in ("./actions/check", "./.github/actions/../check", "./.github/actions//check",
                       "./.github/actions/", "./.github/workflows/ci-tests.yml"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "approved local path"):
                workflow_privacy.check(yaml.safe_dump({"jobs": {"checks": {
                    "runs-on": "ubuntu-24.04", "steps": [workflow_privacy.HOSTED_STEP, {"uses": action}]
                }}}))
        with self.assertRaisesRegex(ValueError, "approved local path"):
            workflow_privacy.check("jobs: {test: {uses: ./.github/workflows/unreviewed.yml}}")

    def test_only_the_main_browser_sweep_may_call_the_ci_pipeline(self):
        caller = "jobs: {sweep: {uses: ./.github/workflows/ci.yml}}"
        workflow_privacy.check(caller, workflow_privacy.PIPELINE_CALLER)
        for path in (None, ".github/workflows/main-guard.yml", "main-browser-sweep.yml",
                     ".github/workflows/main-browser-sweep.yaml"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "External/unreviewed reusable workflow"):
                workflow_privacy.check(caller, path)
        with self.assertRaisesRegex(ValueError, "approved local path"):
            workflow_privacy.check(yaml.safe_dump({"jobs": {"checks": {
                "runs-on": "ubuntu-24.04", "steps": [workflow_privacy.HOSTED_STEP, {"uses": "./.github/workflows/ci.yml"}]
            }}}), workflow_privacy.PIPELINE_CALLER)
        with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as directory:
            folder = Path(directory)
            (folder / "main-browser-sweep.yml").write_text(caller, encoding="utf-8")
            with patch.object(sys, "argv", ["workflow_privacy.py", str(folder)]):
                workflow_privacy.main()
                (folder / "other.yml").write_text(caller, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "External/unreviewed reusable workflow is forbidden: sweep"):
                    workflow_privacy.main()

    def test_unpinned_or_invalid_actions_are_refused(self):
        for action in ("actions/checkout@v4", "actions/cache/restore@main", "actions/checkout@" + "a" * 39,
                       "actions/checkout@" + "z" * 40, "docker://example", "./"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "full commit SHA"):
                workflow_privacy.check(yaml.safe_dump({"jobs": {"checks": {
                    "runs-on": "ubuntu-24.04", "steps": [workflow_privacy.HOSTED_STEP, {"uses": action}]
                }}}))
        with self.assertRaisesRegex(ValueError, "full commit SHA"):
            workflow_privacy.check("jobs: {test: {uses: owner/repo@main}}")

    def test_step_and_default_shells_are_named_shells_only(self):
        hosted = workflow_privacy.HOSTED_STEP
        for shell in ("bash", "sh", "pwsh", "python"):
            with self.subTest(shell=shell):
                workflow_privacy.check(yaml.safe_dump({"jobs": {"checks": {"runs-on": "ubuntu-24.04",
                    "steps": [hosted, {"run": "true", "shell": shell}]}}}))
        for shell in ("./tools/shell", "/usr/bin/bash", "bash {0}", "perl {0}", "${{ vars.SHELL }}"):
            for document in ({"jobs": {"checks": {"runs-on": "ubuntu-24.04", "steps": [hosted, {"run": "true", "shell": shell}]}}},
                             {"defaults": {"run": {"shell": shell}}, "jobs": {"checks": {"runs-on": "ubuntu-24.04", "steps": [hosted]}}}):
                with self.subTest(shell=shell), self.assertRaisesRegex(ValueError, "Workflow shell must be one of"):
                    workflow_privacy.check(yaml.safe_dump(document))

    def test_hosted_label_allowed(self):
        workflow_privacy.check(yaml.safe_dump({"jobs":{"checks":{"runs-on":"ubuntu-24.04","steps":[workflow_privacy.HOSTED_STEP]}}}))

    def test_quoted_or_inline_runner_keys_cannot_hide_nonhosted_label(self):
        workflow_privacy.check(yaml.safe_dump({'jobs':{'checks':{'runs-on':'ubuntu-24.04','steps':[workflow_privacy.HOSTED_STEP]}}}))
        for text in ('"runs-on": self-hosted',"'runs-on': [self-hosted, linux]",'{"runs-on":"self-hosted"}'):
            with self.subTest(text=text),self.assertRaises(ValueError):workflow_privacy.check(text)

    def test_self_hosted_or_unreviewed_runner_is_refused(self):
        for label in ('self-hosted','[self-hosted, linux]','${{ vars.RUNNER }}','{group: private}'):
            with self.subTest(label=label),self.assertRaises(ValueError):workflow_privacy.check("runs-on: "+label)
    def test_name_only_environment_allowed(self):
        workflow_privacy.check(yaml.safe_dump({"jobs":{"publish":{"runs-on":"ubuntu-24.04","environment":{"name":"production"},"steps":[workflow_privacy.HOSTED_STEP]}}}))

    def test_inline_and_block_urls_refused(self):
        for value in ("environment: {name: dev, url: ${{ inputs.address }}}", "environment:\n  name: dev\n  url: https://example.invalid",
                      'environment: {"name": dev, "url": https://example.invalid}', "env:\n  X: ${{ environment.url }}"):
            with self.subTest(value=value), self.assertRaises(ValueError): workflow_privacy.check(value)

    def test_status_url_payloads_refused(self):
        for value in ("gh api statuses -f target_url=https://example.invalid", "gh api deployments/statuses --input body.json # environment_url",
                      'body={"environment_url":"https://example.invalid"}'):
            with self.subTest(value=value), self.assertRaises(ValueError): workflow_privacy.check(value)


class DefaultBranchTests(unittest.TestCase):
    REPO = Path(__file__).resolve().parents[1]

    def test_no_workflow_or_trusted_script_hard_codes_the_integration_branch(self):
        paths = [*sorted((self.REPO / ".github/workflows").glob("*.y*ml")), *sorted((self.REPO / ".github/scripts").glob("*.py")),
                 *sorted((self.REPO / "ci").glob("*.py")), self.REPO / "scripts/affected_tests.py"]
        self.assertGreater(len(paths), 10)
        offenders = []
        for path in paths:
            lines = path.read_text(encoding="utf-8").splitlines()
            for number, line in enumerate(lines):
                where = path.relative_to(self.REPO).as_posix() + ":" + str(number + 1)
                if "refs/heads/dev" in line or "branch=dev" in line or "queue/dev/" in line or line.strip() == "- dev":
                    offenders.append(where)
        self.assertEqual(offenders, [])
        for name, branches in (("main-browser-sweep.yml", ["release/*"]), ("main-guard.yml", ["main"]),
                               ("dependency-graph.yml", ["main"]), ("image.yml", ["main"])):
            doc = yaml.load((self.REPO / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)
            self.assertEqual(doc["on"]["push"]["branches"], branches)
        sweep = yaml.load((self.REPO / ".github/workflows/main-browser-sweep.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(sweep["on"], {
            "schedule": [{"cron": "17 2 * * *"}, {"cron": "47 * * * *"}], "push": {"branches": ["release/*"]},
        })
        self.assertEqual(sweep["permissions"], {"actions": "read", "contents": "read"})
        self.assertEqual(sweep["concurrency"], {
            "group": "${{ github.event.schedule == '47 * * * *' && 'main-browser-sweep' || format('branch-ci-{0}', github.run_id) }}",
            "cancel-in-progress": "false",
        })
        self.assertEqual(set(sweep["jobs"]), {"pipeline", "red-sweep-bug"})
        workflows = self.REPO / ".github/workflows"
        ci = yaml.load((workflows / "ci.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertNotIn("push", ci["on"])
        self.assertNotIn("schedule", ci["on"])
        self.assertEqual(sweep["run-name"], "${{ github.event_name == 'push' && 'Release CI' || "
                         "github.event.schedule == '17 2 * * *' && 'Nightly full CI' || 'Hourly browser sweep' }}")
        shards = yaml.load((workflows / "ci-tests.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(shards["jobs"]["tests"]["name"], "${{ inputs.suite }}")
        self.assertEqual({key: job["with"]["suite"] for key, job in ci["jobs"].items()
                          if job.get("uses") == workflow_privacy.REUSABLE_WORKFLOW},
                         {"unit": "unit", "pr-unit": "unit", "browser": "browser"})
        runner = sweep["jobs"]["pipeline"]
        self.assertEqual(runner["name"], "${{ github.event_name == 'push' && 'Release CI' || 'Main browser sweep' }}")
        self.assertEqual(runner["if"].strip(), "github.event_name == 'push' || (github.event_name == 'schedule'"
                         " && vars.HOSTED_CI_ENABLED == 'true' && !github.event.repository.private"
                         " && (github.event.schedule == '17 2 * * *' || github.run_attempt == 1)"
                         " && github.ref == format('refs/heads/{0}', github.event.repository.default_branch))")
        self.assertNotIn("needs", runner)
        self.assertNotIn("concurrency", runner)
        # A called workflow can only lower the caller's scopes.
        self.assertNotIn("packages", ci["permissions"])
        self.assertNotIn("packages", shards["permissions"])
        shard_scopes = required_scopes([shards])
        self.assertEqual(shard_scopes, {"actions": "read", "contents": "read", "packages": "read"})
        for job in ci["jobs"].values():
            if job.get("uses") == workflow_privacy.REUSABLE_WORKFLOW:
                self.assertEqual(job["permissions"], shard_scopes)
                self.assertNotIn("secrets", job)
            else:
                self.assertNotIn("packages", job.get("permissions", {}))
        self.assertNotIn("secrets", runner)
        called = required_scopes([ci, shards])
        self.assertEqual(set(called.values()), {"read"})
        self.assertEqual(runner["uses"], workflow_privacy.PIPELINE_WORKFLOW)
        self.assertEqual(runner["permissions"], called)
        self.assertEqual(runner["with"], {"browser_sweep": "${{ github.event.schedule == '47 * * * *' }}"})
        self.assertEqual(set(called), {"actions", "contents", "packages", "pull-requests", "issues"})
        for event in sweep["on"]:
            self.assertLessEqual(job_pool.workflow_width(workflows / "main-browser-sweep.yml", event), job_pool.pool())
        bug = sweep["jobs"]["red-sweep-bug"]
        self.assertEqual(bug["needs"], "pipeline")
        self.assertEqual(bug["if"], "${{ !cancelled() && github.event.schedule == '47 * * * *' && needs.pipeline.result == 'failure' }}")
        # The only write scope in this workflow: the bug job files or comments on one issue.
        self.assertEqual(bug["permissions"], {"actions": "read", "contents": "read", "issues": "write"})
        self.assertEqual(bug["steps"][0], workflow_privacy.HOSTED_STEP)
        checkout, filing = bug["steps"][1:]
        self.assertEqual(checkout["with"]["ref"], "${{ github.sha }}")
        self.assertEqual(checkout["with"]["persist-credentials"], "false")
        self.assertEqual(filing["run"], "python3 -I .github/scripts/red_sweep_bug.py")
        self.assertEqual(filing["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertNotIn("branches", ci["on"]["pull_request"])
        self.assertNotIn("merge_group", ci["on"])
        self.assertNotIn("paths", ci["on"]["pull_request"])
        self.assertNotIn("paths-ignore", ci["on"]["pull_request"])
        for suite in ("unit", "browser"):
            self.assertIn(f"needs.checks.outputs.{suite}_count != '0'", ci["jobs"][suite]["if"])
        self.assertNotIn("browser_count", ci["jobs"]["unit"]["if"])
        for job in ("unit", "browser"):
            self.assertEqual(ci["jobs"][job]["uses"], "./.github/workflows/ci-tests.yml")
            for sha in ("base_sha", "census_base_sha", "candidate_sha", "trusted_sha"):
                self.assertEqual(ci["jobs"][job]["with"][sha], "${{ needs.checks.outputs." + sha + " }}")

    def test_scheduled_sweep_keeps_event_controls_when_main_has_advanced(self):
        import trusted_ci
        import trusted_verdict

        ci = yaml.load((self.REPO / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
        pin = next(step for step in ci["jobs"]["checks"]["steps"] if step.get("name") == "Pin the scheduled event in protected history")
        self.assertEqual(pin["if"], "github.event_name == 'schedule'")
        self.assertEqual(pin["working-directory"], ".trusted-controls")
        verdict_pin = next(step for step in ci["jobs"]["ci-gate"]["steps"]
                           if step.get("name") == "Bind the verdict controls to the exact commit used for planning")
        repository = {"default_branch": "main", "full_name": "example/repo"}
        data = {"repository": repository, "schedule": "47 * * * *"}
        workflow = "example/repo/.github/workflows/main-browser-sweep.yml@refs/heads/main"
        with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as directory:
            checkout = Path(directory)

            def git(*args):
                return subprocess.check_output(["git", "-C", directory, *args], stderr=subprocess.PIPE)

            git("init", "-q", "-b", "main")
            for message in ("Sweep event", "Main advances"):
                git("-c", "user.name=CI Fixture", "-c", "user.email=ci@example.test",
                    "commit", "--allow-empty", "-qm", message)
            event_commit = git("rev-parse", "HEAD^").decode().strip()
            main_commit = git("rev-parse", "HEAD").decode().strip()
            self.assertNotEqual(event_commit, main_commit)
            payload = checkout / "event.json"
            payload.write_text(json.dumps(data), encoding="utf-8")
            context = {"GITHUB_SHA": event_commit, "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "schedule",
                       "GITHUB_EVENT_PATH": str(payload), "GITHUB_WORKFLOW_REF": workflow}
            with patch.dict(os.environ, context):
                subprocess.run(["bash", "-e", "-c", pin["run"]], cwd=checkout, check=True, capture_output=True)
                self.assertEqual(git("rev-parse", "HEAD").decode().strip(), event_commit)
                with patch.object(trusted_ci, "TRUSTED", checkout), \
                     patch.object(trusted_ci.policy, "commit", side_effect=lambda sha: sha), \
                     patch.object(trusted_ci, "settings", return_value={"unit_shards": 3, "browser_shards": 3}), \
                     patch.object(trusted_ci, "output") as selected, patch.object(trusted_verdict, "git", side_effect=git):
                    trusted_ci.select()
                    self.assertEqual(selected.call_args.args[0]["candidate_sha"], event_commit)
                    self.assertEqual(selected.call_args.args[0]["trusted_sha"], event_commit)
                    git("switch", "main")
                    with self.assertRaisesRegex(ValueError, "protected event commit"):
                        trusted_ci.select()
                    verdict_env = os.environ | {"TRUSTED_BOOTSTRAP": "false", "TRUSTED_SHA": event_commit}
                    subprocess.run(["bash", "-e", "-c", verdict_pin["run"]], cwd=checkout, env=verdict_env,
                                   check=True, capture_output=True)
                    self.assertEqual(trusted_verdict.policy_context(data, "schedule", event_commit), ("main", event_commit))
                    with self.assertRaisesRegex(ValueError, "protected event commit"):
                        trusted_verdict.policy_context(data, "schedule", main_commit)

    def test_default_branch_image_keeps_the_dev_tag_names(self):
        doc = yaml.load((self.REPO / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
        script = next(step["run"] for step in doc["jobs"]["publish"]["steps"] if step.get("id") == "push")
        block = script[script.index("case "):script.index("esac") + 4]
        commit = "0123456789ab" + "c" * 28
        for default in ("dev", "main", ""):
            other = "main" if default == "dev" else "dev"
            for ref_type, ref_name, expected in (
                    ("branch", default, "img:dev img:dev-0123456789ab" if default else None),
                    ("tag", "v1.2.3-rc.2", None), ("tag", "v1.2.3", None),
                    ("branch", other, None), ("branch", "release/v1.2.3", None), ("branch", "feature", None)):
                with self.subTest(default=default, ref=ref_type + "/" + ref_name):
                    env = {**os.environ, "REF_TYPE": ref_type, "REF_NAME": ref_name, "COMMIT": commit,
                           "DEFAULT_BRANCH": default}
                    result = subprocess.run([SHELL, "-c", 'set -euo pipefail; image=img\n' + block + '\necho "${tags[@]}"'],
                                            env=env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.stdout.strip() if result.returncode == 0 else None, expected, result.stderr)

    def test_public_image_requires_main_and_a_passing_scan_before_push_and_attestation(self):
        doc = yaml.load((self.REPO / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
        jobs = doc["jobs"]
        self.assertEqual(set(doc["on"]), {"push"})
        self.assertEqual(doc["on"]["push"], {"branches": ["main"], "tags": ["v*"]})
        self.assertEqual(doc["permissions"], {"contents": "read"})
        self.assertEqual(jobs["publish"]["permissions"], {
            "contents": "read", "packages": "write", "id-token": "write", "attestations": "write",
        })
        for name, job in jobs.items():
            if name == "hotfix":
                self.assertIs(job["permissions"], jobs["publish"]["permissions"])
                self.assertIs(job["steps"], jobs["publish"]["steps"])
                self.assertEqual(job["needs"], "candidate-source")
                self.assertEqual(job["if"], "github.ref_type == 'tag' && contains(github.ref_name, '-rc.') && "
                                 "needs.candidate-source.outputs.build == 'true' && github.run_attempt == 1")
            elif name not in {"publish", "promote", "staging-handoff"}:
                permissions = job.get("permissions", {})
                self.assertTrue(permissions == "read-all" or
                                (isinstance(permissions, dict) and set(permissions.values()) <= {"read"}))

        scan, login, push, public_push, attest = jobs["publish"]["steps"][-5:]
        self.assertEqual(scan["id"], "scan")
        self.assertNotIn("if", scan)
        scripts = "\n".join(step.get("run", "") for step in jobs["publish"]["steps"])
        self.assertEqual(scripts.count("docker buildx build "), 1)
        self.assertEqual(scripts.count("scripts/scan_public_image.py "), 1)
        self.assertNotIn("continue-on-error", scan)
        self.assertTrue(scan["run"].startswith("set -euo pipefail\n"))
        self.assertIn("--provenance=false", scan["run"])
        self.assertIn('--output "type=docker,dest=$archive" --iidfile "$iid"', scan["run"])
        self.assertIn("--build-arg PUBLIC_IMAGE=1", scan["run"])
        self.assertNotIn("--push", scan["run"])
        self.assertNotIn("--tag", scan["run"])
        self.assertNotIn("docker image tag", scan["run"])
        scanner = 'python3 scripts/scan_public_image.py "$archive" "$base_config" "$image_id"'
        self.assertLess(scan["run"].index(scanner), scan["run"].index("docker image load"))
        passed = f"steps.{scan['id']}.outcome == 'success'"
        self.assertEqual(login["if"], passed)
        self.assertEqual(push["id"], "push")
        self.assertEqual(push["if"], passed)
        self.assertEqual(push["env"]["IMAGE_ID"], "${{ steps.scan.outputs.image-id }}")
        self.assertEqual(public_push["if"], passed)
        self.assertEqual(scan["env"], {
            "COMMIT": "${{ github.sha }}",
            "DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}",
            "DEBIAN_SECURITY_REFRESH": "${{ steps.cache-date.outputs.utc_date }}",
        })
        self.assertEqual(public_push["env"], {
            "PRIMARY_DIGEST": "${{ steps.push.outputs.digest }}",
            "IMAGE": "${{ steps.scan.outputs.public-image }}", "TAG": "${{ steps.scan.outputs.public-tag }}",
            "IMAGE_ID": "${{ steps.scan.outputs.image-id }}",
        })
        self.assertNotIn("outputs", jobs["publish"])
        self.assertEqual({step["name"] for step in (scan, push, public_push, attest)}, image_promotion.BUILD_STEPS)
        self.assertEqual(attest["if"], f"steps.{public_push['id']}.outcome == 'success'")
        self.assertRegex(attest["uses"], r"^actions/attest-build-provenance@[0-9a-f]{40}$")
        self.assertEqual(attest["with"], {
            "subject-name": "${{ steps.scan.outputs.public-image }}",
            "subject-digest": "${{ steps.public_push.outputs.digest }}",
            "push-to-registry": "true",
            "create-storage-record": "false",
        })

    def test_staging_handoff_scopes_release_access_to_candidate_tags(self):
        doc = yaml.load((self.REPO / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
        handoff = doc["jobs"]["staging-handoff"]
        source = doc["jobs"]["candidate-source"]
        self.assertNotIn("needs", source)
        self.assertEqual(source["if"], (
            "github.ref_type == 'tag' && startsWith(github.ref_name, 'v') && contains(github.ref_name, '-rc.')"
        ))
        self.assertEqual(source["permissions"], {"contents": "read", "actions": "read", "security-events": "read"})
        self.assertEqual(handoff["needs"], ["candidate-source", "hotfix"])
        self.assertEqual(handoff["if"], (
            "!cancelled() && " + source["if"] + " && needs.candidate-source.result == 'success' && "
            "((needs.candidate-source.outputs.build == 'true' && needs.hotfix.result == 'success') || "
            "(needs.candidate-source.outputs.build == 'false' && needs.hotfix.result == 'skipped'))"
        ))
        self.assertEqual(handoff["permissions"], {"contents": "write", "actions": "read", "packages": "write"})
        self.assertEqual(handoff["steps"][0], workflow_privacy.HOSTED_STEP)
        self.assertEqual(handoff["steps"][-1]["name"], image_promotion.HANDOFF_STEP)
        self.assertEqual(handoff["steps"][-1]["env"], {
            "GH_TOKEN": "${{ github.token }}",
            "QUALIFICATION": "${{ needs.candidate-source.outputs.qualification }}",
            "GH_REPO": "${{ github.repository }}",
            "DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}",
        })
        for job in doc["jobs"].values():
            for step in job["steps"]:
                if "uses" in step:
                    self.assertRegex(step["uses"], r"^[\w./-]+@[0-9a-f]{40}$")

    def test_final_tags_only_run_the_promotion_job(self):
        doc = yaml.load((self.REPO / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
        jobs = doc["jobs"]
        candidate = "contains(github.ref_name, '-rc.')"
        self.assertEqual(jobs["publish"]["if"],
                         "github.ref_type == 'branch' && github.ref_name == github.event.repository.default_branch && github.run_attempt == 1")
        promotion = jobs["promote"]
        self.assertEqual(promotion["if"], f"github.ref_type == 'tag' && !{candidate}")
        self.assertEqual(promotion["permissions"], {"contents": "read", "packages": "write", "actions": "read"})
        self.assertEqual(promotion["steps"][0], workflow_privacy.HOSTED_STEP)
        self.assertIs(promotion["steps"][0], jobs["publish"]["steps"][0])
        self.assertEqual(promotion["steps"][2]["uses"], jobs["publish"]["steps"][-4]["uses"])
        self.assertEqual(promotion["steps"][-1]["env"], {
            "GH_TOKEN": "${{ github.token }}", "DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}",
        })

    def test_only_public_build_disables_install_time_bytecode(self):
        dockerfile = (self.REPO / "infra/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("ARG PUBLIC_IMAGE=0", dockerfile.splitlines())
        install = dockerfile.split("RUN if [ -n \"$CI_PIP_INDEX_URL\" ]; then", 1)[1].split("\nCOPY ", 1)[0]
        stubs = 'python() { printf "%s\\n" "$@"; }; groupadd() { :; }; useradd() { :; };\n'
        for public in ("0", "1"):
            with self.subTest(public=public):
                env = {**os.environ, "PUBLIC_IMAGE": public, "CI_PIP_INDEX_URL": ""}
                result = subprocess.run([SHELL, "-ec", stubs + 'if [ -n "$CI_PIP_INDEX_URL" ]; then' + install],
                                        env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0)
                self.assertIn("--require-hashes", result.stdout.splitlines())
                self.assertEqual("--no-compile" in result.stdout.splitlines(), public == "1")


def test_staging_handoff_binds_gate_attempt_and_preserves_immutable_asset(tmp_path, capsys):
    repo = DefaultBranchTests.REPO
    doc = yaml.load((repo / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
    script = doc["jobs"]["staging-handoff"]["steps"][-1]["run"]
    repository, tag, commit, annotated = "owner/repo", "v1.2.3-rc.4", "a" * 40, "b" * 40
    ref = f"refs/tags/{tag}"
    signer = f"{repository}/.github/workflows/image.yml"
    digest = "sha256:" + "c" * 64
    image = "ghcr.io/owner/repo-public"
    asset = tmp_path / "handoff.json"
    env = {
        "GITHUB_REPOSITORY": repository, "GITHUB_SHA": commit,
        "GITHUB_RUN_ID": "21", "GITHUB_RUN_ATTEMPT": "2",
        "DEFAULT_BRANCH": "main", "GITHUB_SERVER_URL": "https://github.com", "RUNNER_TEMP": str(tmp_path),
    }
    ci = {"id": 51, "event": "push", "run_attempt": 3, "head_sha": commit, "head_branch": "release/v1.2.3",
          "path": ".github/workflows/main-browser-sweep.yml",
          "head_repository": {"full_name": repository}, "created_at": "2026-01-01T00:00:00Z",
          "status": "completed", "conclusion": "success"}
    gate = {"id": 61, "name": "Release CI / ci-gate-branch", "run_id": 51, "run_attempt": 3, "head_sha": commit,
            "status": "completed", "conclusion": "success", "steps": [
                {"name": "Verify reused merge-group reports", "conclusion": "skipped"},
                {"name": "Trusted source/node/canary/allowance verdict", "conclusion": "success"},
            ]}

    source_ref = "refs/heads/main"
    source = {"workflow_ref": f"{signer}@{source_ref}", "run_id": 31, "run_attempt": 1}

    def run_handoff(*, current_gate=gate, previous=None, prior_status="success", draft=False,
                    ci_runs=(ci,), tag_name=tag, view_error="release not found", source_error=None,
                    wrong_readback=False, publication_fault=None, wrong_source=False,
                    github_ref=None, workflow_suffix=None):
        tag_ref = f"refs/tags/{tag_name}" if github_ref is None else github_ref
        workflow_ref = f"{signer}@{tag_ref if workflow_suffix is None else workflow_suffix}"
        run_env = {**env, "GITHUB_REF_NAME": tag_name, "GITHUB_REF": tag_ref, "GITHUB_WORKFLOW_REF": workflow_ref}
        writes, actions = [], []
        upload = f"https://uploads.github.com/repos/{repository}/releases/71/assets"
        job = {"name": "Publish staging handoff", "head_sha": commit, "run_id": 21}
        raw = json.dumps(previous).encode() if previous else None

        def asset_data(body, *, asset_id=81):
            return {"name": asset.name, "id": asset_id, "state": "uploaded",
                    "digest": image_promotion.handoff_digest(body)}

        def command(args, **kwargs):
            nonlocal raw
            if args[0] == "docker":
                assert args[1:6] == ("buildx", "imagetools", "inspect", "--format", "{{.Manifest.Digest}}")
                if args[6] == f"ghcr.io/{repository}:dev-{commit[:12]}":
                    return "sha256:" + "e" * 64 if wrong_source else digest
                if args[6] == f"{image}:dev-{commit[:12]}":
                    return digest
                assert args[6] in (f"ghcr.io/{repository}:{tag}", f"{image}:{tag}")
                return "sha256:" + "e" * 64 if wrong_readback else digest
            if args[:4] == ["gh", "api", "--method", "POST"]:
                assert args[4:7] == [f"{upload}?name={asset.name}", "--input", str(asset)]
                writes.append("upload")
                raw = asset.read_bytes()
                assert args[7:] == ["-H", "Content-Type: application/json", "-H", f"Content-Length: {len(raw)}"]
                return json.dumps(asset_data(raw))
            tool, endpoint, *options = args[1:]
            if tool == "release":
                if endpoint == "view":
                    assert options == [tag, "--json", "databaseId"]
                    return '{"databaseId": 71}'
                assert endpoint == "create" and "--verify-tag" in options and "--draft" in options
                writes.append("create")
                return ""
            prefix = f"repos/{repository}/"
            assert endpoint.startswith(prefix)
            endpoint = endpoint.removeprefix(prefix)
            if endpoint == "releases/71" and options:
                assert options == ["--method", "PATCH", "-F", "draft=false", "-F", "prerelease=true"]
                writes.append("publish")
                if publication_fault == "patch":
                    assert writes == ["promote", "create", "upload", "publish"]
                    raise subprocess.CalledProcessError(1, args)
                return "{}"
            if endpoint == f"releases/tags/{tag}":
                assert previous or writes[-1] == "publish"
                metadata = asset_data(raw, asset_id=82 if publication_fault == "asset-id" else 81)
                return json.dumps({"id": 71, "tag_name": tag, "draft": False, "prerelease": True,
                                   "assets": [metadata]})
            if endpoint in {"releases/assets/81", "releases/assets/82"}:
                assert options == ["-H", "Accept: application/octet-stream"]
                actions.append("read-published")
                return raw + b" " if publication_fault == "asset-bytes" else raw
            if endpoint == "actions/jobs/90/logs":
                assert options == ["--allow-escape-sequences"]
                actions.append("read-origin-log")
                receipt = image_promotion.publication_record(repository, tag, annotated, commit, workflow_ref,
                                                              21, 1, 90, (71, 81, asset_data(raw)["digest"]))
                if publication_fault == "missing-receipt":
                    return b""
                return (image_promotion.PUBLICATION_PREFIX + json.dumps(receipt)).encode()
            analysis = {"tool": {"name": "CodeQL"}, "commit_sha": commit, "category": "python", "error": ""}
            return json.dumps({
                f"compare/main...{commit}?per_page=1": {"status": "behind"},
                f"git/ref/tags/{tag_name}": {"object": {"type": "tag", "sha": annotated}},
                f"git/tags/{annotated}": {"object": {"type": "commit", "sha": commit}, "tag": tag_name, "message": ""},
                f"actions/runs?head_sha={commit}&per_page=100": [{"workflow_runs": ci_runs}],
                "actions/runs/51/attempts/3/jobs?per_page=100": [{"jobs": [current_gate]}],
                "actions/runs/21/attempts/1": {"id": 21, "run_attempt": 1, "head_sha": commit, "head_branch": tag,
                                              "head_repository": {"full_name": repository}, "event": "push",
                                              "path": image_promotion.IMAGE_WORKFLOW, "status": "completed",
                                              "conclusion": prior_status},
                "actions/runs/21/attempts/1/jobs?per_page=100": [{"jobs": [
                    {**job, "id": 90, "run_attempt": 1, "status": "completed", "conclusion": "success",
                     "steps": [{"name": image_promotion.HANDOFF_STEP, "conclusion": "success"}]},
                ]}],
                "actions/runs/21/attempts/2/jobs?per_page=100": [{"jobs": [] if publication_fault == "job" else [
                    {**job, "id": 91, "run_attempt": 2, "status": "in_progress"},
                ]}],
                "releases/71": {"id": 71, "tag_name": tag, "draft": True, "prerelease": True,
                                "upload_url": upload + "{?name,label}"},
                "code-scanning/analyses?tool_name=CodeQL&ref=refs%2Fheads%2Frelease%2Fv1.2.3&per_page=100&page=1": [
                    analysis, {**analysis, "commit_sha": annotated},
                ],
                "code-scanning/alerts?state=open&ref=refs%2Fheads%2Frelease%2Fv1.2.3&per_page=100": [[]],
                "code-scanning/analyses?tool_name=CodeQL&ref=refs%2Fheads%2Fmain&per_page=100&page=1": [analysis],
                "code-scanning/alerts?state=open&ref=refs%2Fheads%2Fmain&per_page=100": [[]],
            }[endpoint])

        def view(args, **kwargs):
            if args[0] == "docker":
                assert args == ("docker", "buildx", "imagetools", "create", "--prefer-index=false",
                                "--tag", f"ghcr.io/{repository}:{tag}", "--tag", f"{image}:{tag}", f"{image}@{digest}")
                writes.append("promote")
                return SimpleNamespace(returncode=0)
            actions.append("view")
            assert args[:4] == ["gh", "release", "view", tag_name]
            if previous is None and not draft:
                return SimpleNamespace(returncode=1, stderr=view_error + "\n")
            release = {"databaseId": 71, "tagName": tag, "assets": [asset_data(raw)] if raw else [],
                       "isDraft": draft, "isImmutable": not draft, "isPrerelease": True}
            return SimpleNamespace(returncode=0, stdout=json.dumps(release))

        def verified_source(api, actual_repository, server, actual_image, actual_digest, actual_signer, ref, sha):
            assert (actual_repository, actual_image, actual_digest, actual_signer, ref, sha) == (
                repository, image, digest, signer, source_ref, commit)
            if source_error:
                raise SystemExit(source_error)
            return source

        status = 0
        with (patch.object(image_promotion, "verified_build", verified_source),
              patch.dict(os.environ, run_env, clear=True), patch.object(subprocess, "check_output", command),
              patch.object(subprocess, "run", side_effect=view)):
            try:
                outputs = tmp_path / "qualification"
                outputs.write_text("")
                os.environ["GITHUB_OUTPUT"] = str(outputs)
                exec(doc["jobs"]["candidate-source"]["steps"][-1]["run"], {})
                values = dict(line.split("=", 1) for line in outputs.read_text().splitlines())
                assert values["build"] == "false"
                os.environ["QUALIFICATION"] = values["qualification"]
                exec(script, {})
            except SystemExit as error:
                status = error.code
        log = capsys.readouterr().out
        if status == 0 and "upload" in writes:
            assert actions[-1] == "read-published"
            prefix = image_promotion.PUBLICATION_PREFIX
            assert log.startswith(prefix) and len(log.splitlines()) == 1
            assert json.loads(log.removeprefix(prefix)) == {
                "repository": repository, "tag": tag, "tag_object_sha": annotated, "commit": commit,
                "workflow_ref": workflow_ref, "run_id": 21, "run_attempt": 2, "job_id": 91,
                "release_id": 71, "asset_id": 81, "asset_digest": asset_data(raw)["digest"],
            }
        else:
            assert log == ""
        if status == 0 and previous:
            assert actions[-1] == "read-origin-log"
        return status, writes, actions.count("view")

    bad_gate = {**gate, "conclusion": "failure"}
    result, writes, views = run_handoff(current_gate=bad_gate)
    assert "ci-gate-branch did not complete successfully" in result
    assert writes == [] and views == 0 and not asset.exists()

    for excluded in ({"head_branch": "feature"}, {"head_repository": {"full_name": "fork/repo"}},
                     {"event": "pull_request"}, {"event": "schedule"}, {"head_branch": "main"},
                     {"path": ".github/workflows/ci.yml"}, {"path": ".github/workflows/other.yml"}):
        assert run_handoff(ci_runs=({**ci, **excluded},)) == (
            "No protected branch CI run for the peeled tag commit", [], 0,
        )

    manual = {**ci, "path": ".github/workflows/ci.yml", "head_branch": "main", "event": "workflow_dispatch"}
    for status, conclusion in (("completed", "failure"), ("in_progress", None)):
        newer = {**ci, "id": 52, "created_at": "2026-01-01T00:01:00Z", "status": status, "conclusion": conclusion}
        assert run_handoff(ci_runs=(ci, newer)) == ("CI run 52 did not complete successfully", [], 0)
        assert run_handoff(ci_runs=(manual, newer)) == ("CI run 52 did not complete successfully", [], 0)

    direct_gate = {**gate, "name": "ci-gate-branch"}
    reused = {**direct_gate, "steps": [
        {"name": "Verify reused merge-group reports", "conclusion": "success"},
        {"name": "Trusted source/node/canary/allowance verdict", "conclusion": "skipped"},
    ]}
    for incomplete_gate in (reused, {**direct_gate, "steps": []}):
        result, writes, views = run_handoff(ci_runs=(manual,), current_gate=incomplete_gate)
        assert "full-suite CI run at the exact tag commit" in result
        assert writes == [] and views == 0 and not asset.exists()

    assert run_handoff(source_error="No eligible source build") == ("No eligible source build", [], 0)
    assert run_handoff(wrong_source=True) == ("Missing or inconsistent source image digest", [], 0)
    result, writes, views = run_handoff(wrong_readback=True)
    assert "does not resolve to the candidate digest" in result and writes == ["promote"] and views == 1
    assert run_handoff(tag_name="v1.2.3-rc.04") == (
        "Expected a release-candidate tag and its workflow ref", [], 0,
    )
    other_ref = "refs/tags/v1.2.3-rc.5"
    for overrides in ({"github_ref": other_ref, "workflow_suffix": other_ref}, {"workflow_suffix": other_ref}):
        assert run_handoff(**overrides) == ("Expected a release-candidate tag and its workflow ref", [], 0)
    assert run_handoff(view_error="HTTP 403: forbidden") == ("Could not read the release: HTTP 403: forbidden", [], 1)
    assert not asset.exists()

    with pytest.raises(subprocess.CalledProcessError) as failure:
        run_handoff(publication_fault="patch")
    assert "PATCH" in failure.value.cmd and capsys.readouterr().out == ""
    uploaded = asset.read_bytes()
    assert run_handoff(previous=json.loads(uploaded), draft=True) == (
        "The draft release cannot accept a new handoff asset", [], 1,
    )
    assert asset.read_bytes() == uploaded

    result, writes, views = run_handoff()
    assert result == 0 and views == 1
    assert writes == ["promote", "create", "upload", "publish"]
    assert run_handoff(ci_runs=(manual,), current_gate=direct_gate, draft=True)[0] == 0
    full_suite = {**gate, "name": "Main browser sweep / ci-gate", "steps": [step for step in gate["steps"]
                                    if step["name"] == "Trusted source/node/canary/allowance verdict"]}
    nightly = {**ci, "head_branch": "main", "event": "schedule", "display_title": "Nightly full CI"}
    for invalid in ({"path": manual["path"]}, {"display_title": "Hourly browser sweep"},
                    {"display_title": None}, {"head_branch": ci["head_branch"]}):
        assert run_handoff(ci_runs=({**nightly, **invalid},), current_gate=full_suite, draft=True) == (
            "No protected branch CI run for the peeled tag commit", [], 0,
        )
    hourly = {**nightly, "id": 52, "created_at": "2026-01-01T01:00:00Z", "display_title": "Hourly browser sweep"}
    assert run_handoff(ci_runs=(nightly, hourly), current_gate=full_suite, draft=True)[0] == 0
    record = json.loads(asset.read_text())
    assert record["created_at"].endswith("+00:00")
    assert {key: value for key, value in record.items() if key != "created_at"} == {
        "schema_version": 2, "tag_object_sha": annotated, "tag": tag, "commit": commit,
        "image_repository": image, "digest": digest, "source_build": source,
        "source_repository": repository, "workflow_path": ".github/workflows/image.yml",
        "workflow_ref": f"{signer}@{ref}", "run_id": 21, "run_attempt": 2,
        "attestation": {"signer_workflow": signer, "signer_ref": source_ref},
        "gate": {
            "job_id": 61, "run_id": 51, "run_attempt": 3,
            "code_scanning": {"ref": "refs/heads/main", "analyses": 1, "open_high_or_critical": 0},
        },
    }

    assert run_handoff(draft=True) == (0, ["promote", "upload", "publish"], 1)
    previous = {**record, "run_attempt": 1, "gate": {"job_id": 61, "run_id": 51, "run_attempt": 3}}
    assert run_handoff(previous=previous) == (0, [], 1)
    for options, error in (
        ({"previous": previous, "draft": True}, "cannot accept a new handoff"),
        ({"previous": {**previous, "digest": "sha256:" + "d" * 64}}, "different digest"),
        ({"previous": previous, "prior_status": "failure"}, "not a successful push"),
        ({"previous": {**previous, "run_attempt": 2}}, "original attempt"),
        ({"previous": previous, "publication_fault": "missing-receipt"}, "Expected one authenticated"),
        ({"publication_fault": "job"}, "identify the running handoff publisher job"),
    ):
        status, writes, views = run_handoff(**options)
        assert error in status and writes == [] and views == 1
    for fault in ("asset-id", "asset-bytes"):
        status, writes, views = run_handoff(publication_fault=fault)
        assert "does not match" in status and writes == ["promote", "create", "upload", "publish"] and views == 1


@pytest.mark.parametrize("fault", [
    None, "wrong-certificate-run", "missing-predicate-run", "not-hosted", "wrong-commit",
    "wrong-workflow", "wrong-ref", "wrong-event", "failed-attempt", "wrong-attempt",
    "failed-scan", "wrong-job-attempt", "skipped-attestation", "wrong-handoff-attempt",
])
def test_main_build_binds_attestation_to_successful_scan_and_attempt(fault):
    repository, commit, server = "owner/repo", "a" * 40, "https://github.com"
    ref, run_id, attempt = "refs/heads/main", 31, 3
    signer = f"{repository}/{image_promotion.IMAGE_WORKFLOW}"
    image, digest = f"ghcr.io/{repository}-public", "sha256:" + "b" * 64
    invocation = f"{server}/{repository}/actions/runs/{run_id}/attempts/{attempt}"
    certificate = {"runnerEnvironment": "github-hosted", "runInvocationURI": invocation}
    predicate = {
        "buildDefinition": {"internalParameters": {"github": {"runner_environment": "github-hosted"}}},
        "runDetails": {"metadata": {"invocationId": invocation}},
    }
    run = {"id": run_id, "run_attempt": attempt, "path": image_promotion.IMAGE_WORKFLOW, "head_sha": commit,
           "head_branch": "main", "head_repository": {"full_name": repository}, "event": "push",
           "status": "completed", "conclusion": "success"}
    steps = [{"name": name, "conclusion": "success"} for name in sorted(image_promotion.BUILD_STEPS)]
    job = {"name": "Build and publish image", "head_sha": commit, "run_id": run_id, "run_attempt": attempt,
           "status": "completed", "conclusion": "success", "steps": steps}
    expected = {"workflow_ref": f"{signer}@{ref}", "run_id": run_id, "run_attempt": attempt}
    if fault == "wrong-certificate-run":
        certificate["runInvocationURI"] += "1"
    elif fault == "missing-predicate-run":
        predicate["runDetails"]["metadata"].clear()
    elif fault == "not-hosted":
        certificate.pop("runnerEnvironment")
    elif fault == "wrong-commit":
        run["head_sha"] = "d" * 40
    elif fault == "wrong-workflow":
        run["path"] = ".github/workflows/ci.yml"
    elif fault == "wrong-ref":
        run["head_branch"] = "release/v1.2.3"
    elif fault == "wrong-event":
        run["event"] = "workflow_dispatch"
    elif fault == "failed-attempt":
        run["conclusion"] = "failure"
    elif fault == "wrong-attempt":
        run["run_attempt"] = 2
    elif fault == "failed-scan":
        next(step for step in steps if step["name"] == "Build and scan the image")["conclusion"] = "failure"
    elif fault == "wrong-job-attempt":
        job["run_attempt"] = 2
    elif fault == "skipped-attestation":
        next(step for step in steps if step["name"] == "Attest the public image digest")["conclusion"] = "skipped"
    elif fault == "wrong-handoff-attempt":
        expected["run_attempt"] = 2

    def api(path, *args):
        if path.endswith("/jobs?per_page=100"):
            assert args == ("--paginate", "--slurp")
            assert path == f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
            return [{"jobs": [job]}]
        assert path == f"actions/runs/{run_id}/attempts/{attempt}" and not args
        return run

    result = {"verificationResult": {
        "signature": {"certificate": certificate}, "statement": {"predicate": predicate},
    }}
    with patch.object(image_promotion, "output", return_value=json.dumps([result])) as verify:
        args = (api, repository, server, image, digest, signer, ref, commit)
        if fault is None:
            assert image_promotion.verified_build(*args) == expected
            assert image_promotion.verified_build(*args, expected=expected) == expected
        else:
            with pytest.raises(SystemExit, match="No verified GitHub-hosted|No successful scanned"):
                image_promotion.verified_build(*args, expected=expected)
        verify.assert_called_with("gh", "attestation", "verify", f"oci://{image}@{digest}",
                                  "--bundle-from-oci", "--repo", repository, "--signer-workflow", signer,
                                  "--source-ref", ref, "--source-digest", commit, "--format", "json")


@pytest.mark.parametrize(("fault", "error"), [
    (None, None),
    ("hotfix", None),
    ("wrong-hotfix-run", "does not identify the protected source build"),
    ("wrong-hotfix-version", "Unexpected candidate build ref"),
    ("wrong-hotfix-signer", "does not identify the protected source build"),
    ("missing-candidate", "Could not read the published candidate handoff"),
    ("lightweight-final-tag", "Expected an annotated tag"),
    ("missing-binding", "Expected one 'Candidate:"),
    ("ambiguous-binding", "Expected one 'Candidate:"),
    ("legacy", "lacks authenticated publication evidence"),
    ("wrong-commit", "does not identify the candidate image"),
    ("wrong-digest", "differs from the qualified digest"),
    ("wrong-tag-object", "does not bind the candidate and build identities"),
    ("missing-source", "does not identify the protected source build"),
    ("failed-candidate", "not a successful push"),
    ("skipped-handoff", "did not successfully publish the handoff"),
    ("missing-receipt", "Expected one authenticated"),
    ("duplicate-receipt", "Expected one authenticated"),
    ("unsafe-prefix", "Expected one authenticated"),
    ("wrong-release-id", "receipt does not match"),
    ("wrong-asset-id", "receipt does not match"),
    ("wrong-asset-digest", "receipt does not match"),
    ("wrong-attempt", "receipt does not match"),
    ("wrong-job-id", "receipt does not match"),
    ("wrong-repository", "receipt does not match"),
    ("wrong-workflow", "receipt does not match"),
    ("wrong-receipt-tag-object", "receipt does not match"),
    ("duplicate-receipt-key", "Malformed handoff publication receipt"),
    ("wrong-json-type", "receipt does not match"),
    ("final-readback", "does not resolve to the candidate digest"),
])
def test_final_tag_promotes_only_the_authenticated_candidate_handoff(tmp_path, fault, error):
    workflow = DefaultBranchTests.REPO / ".github/workflows/image.yml"
    script = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader)["jobs"]["promote"]["steps"][-1]["run"]
    repository, tag, commit = "owner/repo", "v1.2.3", "a" * 40
    signer = f"{repository}/{image_promotion.IMAGE_WORKFLOW}"
    digest, other_digest = "sha256:" + "b" * 64, "sha256:" + "c" * 64
    primary = f"ghcr.io/{repository}"
    image = f"{primary}-public"
    candidate, final_object, candidate_object = f"{tag}-rc.10", "e" * 40, "f" * 40
    ref = f"refs/tags/{candidate}"
    workflow_ref = f"{signer}@{ref}"
    binding = f"Candidate: {candidate} {digest}"
    message = "Release" if fault == "missing-binding" else binding
    if fault == "ambiguous-binding":
        message += f"\nCandidate: {tag}-rc.11 {other_digest}"
    source_ref = ref if fault == "hotfix" else "refs/heads/main"
    source_build = {"workflow_ref": f"{signer}@{source_ref}", "run_id": 21 if fault == "hotfix" else 31,
                    "run_attempt": 1}
    record = {"schema_version": 2, "tag_object_sha": candidate_object, "source_repository": repository,
              "tag": candidate, "commit": commit, "image_repository": image, "digest": digest,
              "workflow_path": image_promotion.IMAGE_WORKFLOW, "workflow_ref": workflow_ref,
              "run_id": 21, "run_attempt": 1, "source_build": source_build,
              "attestation": {"signer_workflow": signer, "signer_ref": source_ref}}
    record.update({
        "legacy": {"schema_version": 1}, "wrong-commit": {"commit": "d" * 40},
        "wrong-digest": {"digest": other_digest}, "wrong-tag-object": {"tag_object_sha": final_object},
        "missing-source": {"source_build": None},
        "wrong-hotfix-run": {"attestation": {"signer_workflow": signer, "signer_ref": ref},
                             "source_build": {**source_build, "workflow_ref": workflow_ref}},
        "wrong-hotfix-version": {"attestation": {"signer_workflow": signer, "signer_ref": "refs/tags/v1.2.4-rc.1"}},
        "wrong-hotfix-signer": {"attestation": {"signer_workflow": signer, "signer_ref": ref}},
    }.get(fault, {}))
    raw = json.dumps(record).encode()
    asset_digest = image_promotion.handoff_digest(raw)
    receipt = image_promotion.publication_record(repository, candidate, candidate_object, commit, workflow_ref,
                                                  21, 1, 61, (71, 81, asset_digest))
    receipt.update({
        "wrong-release-id": {"release_id": 72}, "wrong-asset-id": {"asset_id": 82},
        "wrong-asset-digest": {"asset_digest": other_digest}, "wrong-attempt": {"run_attempt": 2},
        "wrong-job-id": {"job_id": 62}, "wrong-repository": {"repository": "other/repo"},
        "wrong-workflow": {"workflow_ref": f"{signer}@refs/heads/main"},
        "wrong-receipt-tag-object": {"tag_object_sha": final_object}, "wrong-json-type": {"run_attempt": True},
    }.get(fault, {}))
    encoded = json.dumps(receipt)
    if fault == "duplicate-receipt-key":
        encoded = '{"asset_id":81,' + encoded[1:]
    line = ("2026-12-12T01:15:41.0167628Z " + image_promotion.PUBLICATION_PREFIX + encoded).encode()
    # Actions logs can include a BOM, CRLF, timestamps and terminal controls on unrelated lines.
    log = b"\xef\xbb\xbf2026-12-12T01:15:40.0000000Z \x1b[32mstart\x1b[0m\r\n"
    if fault == "duplicate-receipt":
        log += line + b"\r\n" + line
    elif fault == "unsafe-prefix":
        log += b"\x1b[32m" + line
    elif fault != "missing-receipt":
        log += line + b"\r\n"

    env = {"GITHUB_REPOSITORY": repository, "GITHUB_SHA": commit, "GITHUB_REF_NAME": tag,
           "DEFAULT_BRANCH": "main", "GITHUB_SERVER_URL": "https://github.com",
           "GITHUB_WORKFLOW_REF": f"{signer}@refs/tags/{tag}", "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    tag_target = {"type": "commit", "sha": commit}
    responses = {
        f"git/ref/tags/{tag}": {"object": {"type": "commit" if fault == "lightweight-final-tag" else "tag",
                                         "sha": final_object}},
        f"git/tags/{final_object}": {"tag": tag, "message": message, "object": tag_target},
        f"git/ref/tags/{candidate}": {"object": {"type": "tag", "sha": candidate_object}},
        f"git/tags/{candidate_object}": {"tag": candidate, "message": "", "object": tag_target},
        f"releases/tags/{candidate}": {"id": 71, "tag_name": candidate, "prerelease": True, "draft": False,
                                       "assets": [{"id": 81, "name": "handoff.json", "digest": asset_digest,
                                                   "state": "uploaded"}]},
        "actions/runs/21/attempts/1": {
            "id": 21, "run_attempt": 1, "head_sha": commit, "head_branch": candidate,
            "head_repository": {"full_name": repository}, "event": "push", "status": "completed",
            "conclusion": "failure" if fault == "failed-candidate" else "success",
            "path": image_promotion.IMAGE_WORKFLOW,
        },
        "actions/runs/21/attempts/1/jobs?per_page=100": [{"jobs": [{
            "id": 61, "name": "Publish staging handoff", "head_sha": commit, "run_id": 21, "run_attempt": 1,
            "status": "completed", "conclusion": "success", "steps": [{
                "name": image_promotion.HANDOFF_STEP, "conclusion": "skipped" if fault == "skipped-handoff" else "success",
            }],
        }]}],
    }
    readbacks = []

    def output(args, **kwargs):
        if args[:2] == ("gh", "api"):
            path = args[2].removeprefix(f"repos/{repository}/")
            if path == f"releases/tags/{candidate}" and fault == "missing-candidate":
                raise subprocess.CalledProcessError(1, args)
            if path == "releases/assets/81":
                assert args[3:] == ("-H", "Accept: application/octet-stream")
                return raw
            if path == "actions/jobs/61/logs":
                assert args[3:] == ("--allow-escape-sequences",)
                return log
            args_expected = ("--paginate", "--slurp") if "/jobs?" in path else ()
            assert args[3:] == args_expected
            return json.dumps(responses[path])
        assert args[:6] == ("docker", "buildx", "imagetools", "inspect", "--format", "{{.Manifest.Digest}}")
        readbacks.append(args[-1])
        return other_digest if fault == "final-readback" and args[-1] == f"{image}:{tag}" else digest

    with (patch.object(image_promotion, "verified_build", return_value=source_build) as verify,
          patch.dict(os.environ, env, clear=True), patch.object(subprocess, "check_output", output),
          patch.object(subprocess, "run") as promote):
        if error is None:
            exec(script, {})
        else:
            with pytest.raises(SystemExit, match=re.escape(error)):
                exec(script, {})
    if error is None or fault == "final-readback":
        assert verify.call_args.args[1:] == (repository, "https://github.com", image, digest, signer,
                                            source_ref, commit)
        assert verify.call_args.kwargs == {"expected": source_build}
        assert readbacks == [f"{primary}:{candidate}", f"{image}:{candidate}", f"{primary}:{tag}", f"{image}:{tag}"]
        promote.assert_called_once_with(("docker", "buildx", "imagetools", "create", "--prefer-index=false",
                                         "--tag", f"{primary}:{tag}", "--tag", f"{image}:{tag}", f"{image}@{digest}"),
                                        check=True, timeout=120)
    else:
        verify.assert_not_called()
        promote.assert_not_called()
        assert readbacks == []


def test_public_publish_stops_on_scan_failure_or_config_mismatch(tmp_path):
    repo = DefaultBranchTests.REPO
    doc = yaml.load((repo / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
    steps = {step.get("id"): step for step in doc["jobs"]["publish"]["steps"]}
    published = "sha256:" + "a" * 64

    def run(step, stubs, **values):
        output = tmp_path / "github-output"
        output.write_text("")
        env = {**os.environ, "GITHUB_OUTPUT": output.as_posix(), "GITHUB_STEP_SUMMARY": "/dev/null", **values}
        result = subprocess.run([SHELL, "-c", stubs + steps[step]["run"]],
                                env=env, cwd=repo, capture_output=True, text=True, timeout=30)
        return result.returncode, output.read_text().splitlines()

    scan = """
docker() {
  case "$1/$2" in
    buildx/build) printf '%s' "$IMAGE_ID" > "$RUNNER_TEMP/image-id" ;;
    image/load) return 91 ;;
  esac
}
git() { :; }
python3() { return 44; }
"""
    runtime = {"RUNNER_TEMP": tmp_path.as_posix(), "COMMIT": "0" * 40, "GITHUB_REPOSITORY": "owner/repo",
               "GITHUB_SERVER_URL": "", "IMAGE_ID": "matching"}
    assert run("scan", scan, **runtime) == (44, [])

    trace = tmp_path / "registry"
    push = """
docker() {
  case "$1/$2" in
    image/tag) [[ "$3" == "$IMAGE_ID" ]] ;;
    buildx/imagetools) [[ "$3/$4" == "inspect/--raw" && "$5" == "$PUBLISHED_IMAGE@$PUBLISHED" ]] ;;
    push/*)
      printf '%s\n' "$2" >> "$TRACE"
      printf '%s: digest: %s\n' "${2##*:}" "$PUBLISHED"
      ;;
    *) return 90 ;;
  esac
}
jq() { printf '%s\n' "$REMOTE_CONFIG"; }
"""
    primary = "ghcr.io/owner/repo"
    public = primary + "-public"
    for step, ref_type, ref_name, image, tags in (
        ("push", "branch", "main", primary, ["dev", "dev-000000000000"]),
        ("public_push", "branch", "main", public, ["dev-000000000000"]),
        ("push", "tag", "v1.2.3-rc.4", primary, ["hotfix-" + "0" * 40]),
        ("public_push", "tag", "v1.2.3-rc.4", public, ["hotfix-" + "0" * 40]),
    ):
        for remote in ("wrong", "matching"):
            trace.write_text("")
            result = run(step, push, **runtime, IMAGE=image, TAG=tags[0], REF_TYPE=ref_type, REF_NAME=ref_name,
                         DEFAULT_BRANCH="main", REMOTE_CONFIG=remote, PUBLISHED=published, PRIMARY_DIGEST=published,
                         GITHUB_JOB="hotfix" if ref_type == "tag" else "publish",
                         PUBLISHED_IMAGE=image, TRACE=trace.as_posix())
            expected = [f"digest={published}"] if remote == "matching" else []
            assert result == (int(remote != "matching"), expected)
            assert trace.read_text().splitlines() == [f"{image}:{tag}" for tag in tags]
    assert run("public_push", push, **runtime, IMAGE=public, TAG="dev-000000000000", REMOTE_CONFIG="matching",
               PUBLISHED=published, PRIMARY_DIGEST="sha256:" + "b" * 64,
               PUBLISHED_IMAGE=public, TRACE=trace.as_posix()) == (1, [])


def image_tar(files):
    data = BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, BytesIO(content))
    return data.getvalue()


def image_digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def test_image_build_step_requires_verified_layers_without_findings(tmp_path):
    repo = DefaultBranchTests.REPO
    doc = yaml.load((repo / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
    scan = next(step["run"] for step in doc["jobs"]["publish"]["steps"] if step.get("id") == "scan")
    stubs = """
git() { :; }
python3() { "$TEST_PYTHON" "$@"; }
docker() {
  case "$1/$2" in
    buildx/imagetools) cat "$FIXTURE_BASE" ;;
    buildx/create) : ;;
    buildx/build)
      while (( $# )); do
        case "$1" in
          --output) cp "$FIXTURE_ARCHIVE" "${2#type=docker,dest=}"; shift ;;
          --iidfile) printf '%s' "$FIXTURE_ID" > "$2"; shift ;;
          --tag|--push) return 90 ;;
        esac
        shift
      done
      ;;
    image/load) echo 'loaded' >> "$TRACE" ;;
    *) return 90 ;;
  esac
}
"""
    base = image_tar({"base.txt": b"clean"})
    # Construct synthetic values at runtime so the source tree stays clean.
    marker = ("gh" + "p_" + "aB3d" * 9).encode()
    address = ("10." + "20.30.40").encode()
    base_config = tmp_path / "base.json"
    fixture = tmp_path / "fixture.tar"
    output = tmp_path / "output"
    trace = tmp_path / "trace"

    def config(layers):
        return json.dumps({"os": "linux", "architecture": "amd64",
                           "rootfs": {"type": "layers", "diff_ids": [image_digest(layer) for layer in layers]}}).encode()

    base_config.write_bytes(config([base]))
    for expected in (0, 1, 2):
        first = image_tar({"removed.txt": marker + b"\n" + address if expected == 1 else b"clean"})
        later = image_tar({".wh.removed.txt": b""})
        content = config([base, first, later])
        manifest = [{"Config": "config.json", "Layers": ["base.tar", "first.tar", "later.tar"]}]
        fixture.write_bytes(image_tar({"manifest.json": json.dumps(manifest).encode(), "config.json": content,
                                       "base.tar": base, "first.tar": first, "later.tar": later}))
        output.write_bytes(b"")
        trace.write_bytes(b"")
        image_id = image_digest(b"wrong config" if expected == 2 else content)
        env = {**os.environ, "GITHUB_OUTPUT": output.as_posix(), "RUNNER_TEMP": tmp_path.as_posix(),
               "GITHUB_REPOSITORY": "owner/repo", "GITHUB_SERVER_URL": "", "COMMIT": "0" * 40,
               "TEST_PYTHON": Path(sys.executable).as_posix(), "FIXTURE_BASE": base_config.as_posix(),
               "FIXTURE_ARCHIVE": fixture.as_posix(), "FIXTURE_ID": image_id, "TRACE": trace.as_posix()}
        result = subprocess.run([SHELL, "-c", stubs + scan], env=env, cwd=repo, capture_output=True, timeout=30)
        assert result.returncode == expected
        assert all(value not in result.stdout + result.stderr for value in (marker, address))
        if expected:
            assert output.read_bytes() == trace.read_bytes() == b""
            if expected == 1:
                assert result.stdout.splitlines()[:3] == [b"github-token: 1", b"ipv4: 1", b"Image privacy scan: 2 hits"]
            else:
                assert b"Image privacy scan could not verify or read its inputs." in result.stderr
        else:
            assert b"Image privacy scan: 0 hits" in result.stdout
            assert output.read_text().splitlines() == [
                f"image-id={image_id}", "public-image=ghcr.io/owner/repo-public", "public-tag=dev-000000000000",
            ]
            assert trace.read_text().splitlines() == ["loaded"]


def test_image_build_uses_read_only_cache_on_pr_and_writes_only_on_main_push(tmp_path):
    repo = DefaultBranchTests.REPO
    dockerfile = (repo / "infra/Dockerfile").read_text(encoding="utf-8")
    arg_pos = dockerfile.index("ARG DEBIAN_SECURITY_REFRESH=0\n")
    apt_pos = dockerfile.index("apt-get upgrade")
    assert arg_pos < apt_pos
    refresh_block = dockerfile[arg_pos:apt_pos]
    assert ': "${DEBIAN_SECURITY_REFRESH}"' in refresh_block

    doc = yaml.load((repo / ".github/workflows/image.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    publish = doc["jobs"]["publish"]
    steps = publish["steps"]
    date_index = next(i for i, step in enumerate(steps) if step.get("id") == "cache-date")
    cache_index = next(i for i, step in enumerate(steps) if step.get("id") == "buildx-cache")
    scan_index = next(i for i, step in enumerate(steps) if step.get("id") == "scan")
    assert date_index < cache_index < scan_index
    assert "date -u +%Y-%m-%d" in steps[date_index]["run"]
    cache_step = steps[cache_index]
    assert re.fullmatch(r"actions/cache@[0-9a-f]{40}", cache_step["uses"])
    assert cache_step["with"]["path"] == "${{ runner.temp }}/buildx-cache"
    assert cache_step["with"]["key"] == (
        "image-buildx-v1-${{ runner.os }}-${{ runner.arch }}-${{ steps.cache-date.outputs.utc_date }}-"
        "${{ hashFiles('infra/Dockerfile', 'package.json', 'package-lock.json', 'requirements/postgres.lock') }}"
    )
    assert cache_step["with"]["restore-keys"].strip() == "image-buildx-v1-${{ runner.os }}-${{ runner.arch }}-"

    scan_step = steps[scan_index]
    assert scan_step["env"]["DEFAULT_BRANCH"] == "${{ github.event.repository.default_branch }}"
    assert scan_step["env"]["DEBIAN_SECURITY_REFRESH"] == "${{ steps.cache-date.outputs.utc_date }}"
    scan_run = scan_step["run"]
    assert '"$DEFAULT_BRANCH"' in scan_run
    assert '== main' not in scan_run
    stubs = """
git() { :; }
python3() { return "${SCAN_STATUS:-0}"; }
docker() {
  case "$1/$2" in
    buildx/imagetools) printf '{}' ;;
    buildx/create) : ;;
    buildx/build)
      shift 2
      printf '%s\\n' "$@" > "$ARGS_FILE"
      while (( $# )); do
        case "$1" in
          --iidfile) printf 'sha256:%064d' 0 > "$2"; shift ;;
          --cache-to)
            dest="${2#*dest=}"
            dest="${dest%%,*}"
            mkdir -p "$dest"
            printf 'fresh' > "$dest/index.json"
            shift
            ;;
        esac
        shift
      done
      ;;
    image/load) : ;;
    *) return 90 ;;
  esac
}
"""
    for case_name, event_name, ref_type, ref_name, default_branch, warm, scan_status, expect_from, expect_to, expect_fresh in (
        ("pr_warm_read_only", "pull_request", "branch", "feature", "main", True, 0, True, False, False),
        ("main_push_warm", "push", "branch", "main", "main", True, 0, True, True, True),
        ("custom_default_branch_push", "push", "branch", "trunk", "trunk", True, 0, True, True, True),
        ("empty_default_branch_refused", "push", "branch", "main", "", True, 0, True, False, False),
        ("main_push_cold", "push", "branch", "main", "main", False, 0, False, True, True),
        ("main_push_scan_fail", "push", "branch", "main", "main", True, 1, True, True, False),
        ("other_branch_push", "push", "branch", "release/v0.1.2", "main", True, 0, True, False, False),
    ):
        case_dir = tmp_path / case_name
        case_dir.mkdir()
        cache_dir = case_dir / "buildx-cache"
        if warm:
            cache_dir.mkdir()
            (cache_dir / "index.json").write_text("warm", encoding="utf-8")
        args_file = case_dir / "buildx-args"
        gh_out = case_dir / "github-output"
        gh_out.write_text("", encoding="utf-8")
        env = {
            **os.environ,
            "RUNNER_TEMP": case_dir.as_posix(),
            "GITHUB_OUTPUT": gh_out.as_posix(),
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_EVENT_NAME": event_name,
            "GITHUB_REF_TYPE": ref_type,
            "GITHUB_REF_NAME": ref_name,
            "DEFAULT_BRANCH": default_branch,
            "DEBIAN_SECURITY_REFRESH": "2026-12-14",
            "COMMIT": "0" * 40,
            "ARGS_FILE": args_file.as_posix(),
            "SCAN_STATUS": str(scan_status),
        }
        result = subprocess.run([SHELL, "-c", stubs + scan_run], env=env, cwd=repo, capture_output=True, text=True, timeout=30)
        assert result.returncode == scan_status, f"{case_name}: {result.stderr}"
        args = args_file.read_text(encoding="utf-8").splitlines()
        assert ("--cache-from" in args) is expect_from, case_name
        assert ("--cache-to" in args) is expect_to, case_name
        assert "DEBIAN_SECURITY_REFRESH=2026-12-14" in args, case_name
        if expect_from:
            assert f"type=local,src={cache_dir.as_posix()}" in args, case_name
        if expect_to:
            assert f"type=local,dest={(case_dir / 'buildx-cache-new').as_posix()},mode=max" in args, case_name
        if expect_fresh:
            assert (cache_dir / "index.json").read_text(encoding="utf-8") == "fresh", case_name
        elif warm:
            assert (cache_dir / "index.json").read_text(encoding="utf-8") == "warm", case_name


def test_public_image_scan_verifies_upstream_content_and_scans_the_rest(tmp_path, capsys):
    from scripts import scan_public_image

    marker = "planted value"

    image = tmp_path / "image.tar"
    base_config = tmp_path / "base.json"
    exceptions = tmp_path / "exceptions.json"
    upstream = marker.encode()
    dpkg_status = "var/lib/dpkg/status"
    dpkg_line = b"Depends: " + upstream + b"\xff"
    base_status = b"Version: 1\n" + dpkg_line + b"\n"
    base_layer = image_tar({"base.txt": upstream, dpkg_status: base_status})
    upgraded_status = b"Version: 2\n" + dpkg_line + b"\n\nPackage: extra\nVersion: 1\n"
    root = "usr/local/lib/python3.13/site-packages"
    installed = f"{root}/module.py"
    record = f"{root}/module.dist-info/RECORD"
    wheel_digest = base64.urlsafe_b64encode(hashlib.sha256(upstream).digest()).decode().rstrip("=")
    wheel_record = f"module.py,sha256={wheel_digest},{len(upstream)}\n".encode()
    excepted = "generated.bin"
    exceptions.write_text(json.dumps({excepted: {hashlib.sha256(upstream).hexdigest(): ["test-pattern"]}}))

    def config(layers, value="clean"):
        return {"os": "linux", "architecture": "amd64", "rootfs": {"type": "layers", "diff_ids": layers},
                "config": {"Env": [f"VALUE={value}"]}}

    def make_image(files, later, *, value="clean", changed_base=False, missing_config=False):
        layers = [base_layer, image_tar(files), image_tar(later)]
        content = json.dumps(config([image_digest(layer) for layer in layers], value)).encode()
        manifest = [{"Config": "config.json", "Layers": ["base.tar.gz", "first.tar", "second.tar"]}]
        members = {
            "manifest.json": json.dumps(manifest).encode(),
            "base.tar.gz": gzip.compress(image_tar({"new-base.txt": upstream}) if changed_base else base_layer),
            "first.tar": layers[1],
            "second.tar": layers[2],
        }
        if not missing_config:
            members["config.json"] = content
        image.write_bytes(image_tar(members))
        return image_digest(content)

    def findings(text):
        return [(number, "test-pattern") for number, line in enumerate(text.split("\n"), 1) if marker in line]

    base_config.write_text(json.dumps(config([image_digest(base_layer)])))
    good = {installed: upstream, record: wheel_record, excepted: upstream, dpkg_status: upgraded_status}
    removed = {".wh.removed.txt": b""}
    with (patch.dict(sys.modules, {"privacy_check": SimpleNamespace(findings=findings)}),
          patch.object(scan_public_image, "EXCEPTIONS", exceptions)):
        for files, later, value, expected in (
            (good, removed, "clean", 0),
            (good, removed, marker, 1),
            ({**good, "removed.txt": upstream}, removed, "clean", 1),
            ({**good, installed: upstream + b" changed"}, removed, "clean", 1),
            ({installed: upstream}, removed, "clean", 1),
            (good, {installed: upstream}, "clean", 1),
            ({**good, excepted: upstream + b" changed"}, removed, "clean", 1),
            ({**good, "new.bin": upstream}, removed, "clean", 1),
            ({**good, dpkg_status: upgraded_status + upstream + b"\n"}, removed, "clean", 1),
            ({**good, dpkg_status: upgraded_status.replace(b"\xff", b"\xfe")}, removed, "clean", 1),
            ({**good, "var/lib/dpkg/status-old": dpkg_line}, removed, "clean", 1),
        ):
            image_id = make_image(files, later, value=value)
            assert scan_public_image.main(image, base_config, image_id) == expected
            result = capsys.readouterr()
            assert marker not in result.out + result.err
            assert f"Image privacy scan: {expected} hits" in result.out
            if not expected:
                assert f"skipped_files=3 skipped_bytes={2 * len(upstream) + len(base_status)} excepted_hits=2" in result.out
        for changes in ({"changed_base": True}, {"missing_config": True}):
            image_id = make_image(good, removed, **changes)
            assert scan_public_image.main(image, base_config, image_id) == 2
        image_id = make_image(good, removed)
        assert scan_public_image.main(image, base_config, image_digest(b"wrong cfg")) == 2
        base_config.write_text(json.dumps(config([image_digest(b"wrong base")])))
        assert scan_public_image.main(image, base_config, image_id) == 2


@pytest.mark.parametrize("fault", [
    "unprotected", "stale-tip", "wrong-ci", "unknown-comparison", "truncated", "missing-current",
    "wrong-commit", "wrong-repo", "duplicate", "expired-origin", "different-version", "main-push",
])
def test_hotfix_build_requires_protected_tip_and_complete_image_history(fault):
    repository, commit, tag = "owner/repo", "a" * 40, "v1.2.3-rc.2"
    release = "release/v1.2.3"
    run = {"id": 21, "event": "push", "head_branch": tag, "head_sha": commit,
           "head_repository": {"full_name": repository}, "path": image_promotion.IMAGE_WORKFLOW}
    runs = [run]
    if fault == "missing-current":
        run["id"] = 22
    if fault == "wrong-commit":
        run["head_sha"] = "b" * 40
    if fault == "wrong-repo":
        run["head_repository"] = {"full_name": "elsewhere/repo"}
    if fault == "duplicate":
        runs.append({**run, "id": 19})
    if fault in ("different-version", "main-push"):
        runs.append({**run, "id": 20, "head_branch": "main" if fault == "main-push" else "v1.2.4-rc.1"})

    def api(path, *args):
        if path == f"compare/main...{commit}?per_page=1":
            return {"status": "unknown" if fault == "unknown-comparison" else "ahead"}
        if path == "branches/release%2Fv1.2.3":
            return {"name": release, "protected": fault != "unprotected",
                    "commit": {"sha": "b" * 40 if fault == "stale-tip" else commit}}
        assert path == f"actions/workflows/image.yml/runs?event=push&head_sha={commit}&per_page=100"
        assert args == ("--paginate", "--slurp")
        return [{"total_count": len(runs) + int(fault == "truncated"), "workflow_runs": runs}]

    args = (api, repository, "main", tag, commit, "main" if fault == "wrong-ci" else release, 21)
    refs = f"{commit}\trefs/tags/{tag}^{{}}"
    if fault == "expired-origin":
        refs += f"\n{commit}\trefs/tags/v1.2.3-rc.1^{{}}"
    with patch.object(image_promotion, "output", return_value=refs):
        if fault == "main-push":
            assert image_promotion.candidate_source(*args) == "refs/heads/main"
        else:
            with pytest.raises(SystemExit):
                image_promotion.candidate_source(*args)


@pytest.mark.parametrize("publishing", [False, True])
@pytest.mark.parametrize("fault", [None, "wrong-run", "wrong-state", "scan", "attestation", "wrong-job"])
def test_hotfix_requires_the_exact_completed_build_job(publishing, fault):
    repository, commit, tag = "owner/repo", "a" * 40, "v1.2.3-rc.1"
    server = "https://github.com"
    ref = f"refs/tags/{tag}"
    signer = f"{repository}/{image_promotion.IMAGE_WORKFLOW}"
    expected = {"workflow_ref": f"{signer}@{ref}", "run_id": 21, "run_attempt": 1}
    invocation = f"{server}/{repository}/actions/runs/{22 if fault == 'wrong-run' else 21}/attempts/1"
    provenance = [({"runInvocationURI": invocation}, {"runDetails": {"metadata": {"invocationId": invocation}}})]
    steps = [{"name": name, "conclusion": "success"} for name in image_promotion.BUILD_STEPS]
    if fault in ("scan", "attestation"):
        step = "Build and scan the image" if fault == "scan" else "Attest the public image digest"
        next(item for item in steps if item["name"] == step)["conclusion"] = "skipped"
    active = publishing != (fault == "wrong-state")

    def api(path, *args):
        if path == "actions/runs/21/attempts/1":
            return {"id": 21, "run_attempt": 1, "head_sha": commit, "head_branch": tag, "event": "push",
                    "head_repository": {"full_name": repository}, "path": image_promotion.IMAGE_WORKFLOW,
                    "status": "in_progress" if active else "completed", "conclusion": None if active else "success"}
        assert path == "actions/runs/21/attempts/1/jobs?per_page=100"
        return [{"jobs": [{"name": "Build and publish image" if fault == "wrong-job" else "Build hotfix image",
                           "head_sha": commit, "run_id": 21, "run_attempt": 1, "status": "completed",
                           "conclusion": "success", "steps": steps}]}]

    args = (api, repository, server, "ghcr.io/owner/repo-public", "sha256:" + "c" * 64, signer, ref, commit, expected)
    with patch.object(image_promotion, "verified_provenance", return_value=provenance) as verify:
        if fault:
            with pytest.raises(SystemExit):
                image_promotion.verified_build(*args, publishing=publishing)
        else:
            assert image_promotion.verified_build(*args, publishing=publishing) == expected
        verify.assert_called_once_with(repository, *args[3:8])


if __name__ == "__main__":
    unittest.main()
