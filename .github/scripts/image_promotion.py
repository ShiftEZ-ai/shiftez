"""Verify and promote an immutable image manifest through the release workflow."""
import hashlib
import json
import re
from pathlib import Path
import subprocess
import time
from tempfile import TemporaryDirectory
from urllib.parse import quote

HOTFIX_VERSION = "v0.1.2"
HOTFIX_CANDIDATE = f"{HOTFIX_VERSION}-rc.3"
HOTFIX_REF = f"refs/heads/release/{HOTFIX_VERSION}"
SHIPPED_COMMIT = "4715e2f108c52046c0d73ab6e168fea714aa5ca5"
RELEASE_STEP = "Verify the protected hotfix source"
TRUSTED_VERDICT = "Trusted source/node/canary/allowance verdict"
REVIEW_VERDICT = "Verify independent critical review verdict"
IMAGE_WORKFLOW = ".github/workflows/image.yml"
BUILD_STEPS = {
    "Build and scan the image",
    "Push and inspect the scanned image",
    "Push and inspect the scanned public image",
    "Attest the public image digest",
}
PLAN_SEAL_STEP = "Verify the Checks plan seal"
HANDOFF_STEP = "Verify gates, promote the image and publish the handoff"
HANDOFF_ASSET = "handoff.json"
PUBLICATION_PREFIX = "HANDOFF_PUBLICATION_V1 "
LOG_TIMESTAMP = r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z )?"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
SHA = re.compile(r"[0-9a-f]{40}")


def output(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


def manifest_digest(ref):
    return output("docker", "buildx", "imagetools", "inspect", "--format", "{{.Manifest.Digest}}", ref)


def readback(primary, image, tag, digest):
    for ref in (f"{primary}:{tag}", f"{image}:{tag}"):
        if manifest_digest(ref) != digest:
            raise SystemExit(f"{ref} does not resolve to the candidate digest {digest}")


def promote(primary, image, tag, digest):
    # A single manifest must keep its media type and digest.
    subprocess.run(("docker", "buildx", "imagetools", "create", "--prefer-index=false",
                    "--tag", f"{primary}:{tag}", "--tag", f"{image}:{tag}", f"{image}@{digest}"),
                   check=True, timeout=120)
    readback(primary, image, tag, digest)


def annotated_tag(api, tag, commit):
    target = api(f"git/ref/tags/{tag}")["object"]
    if target["type"] != "tag" or not SHA.fullmatch(target["sha"]):
        raise SystemExit(f"Expected an annotated tag for {tag}")
    annotation = api(f"git/tags/{target['sha']}")
    if annotation["tag"] != tag or (annotation["object"]["type"], annotation["object"]["sha"]) != ("commit", commit):
        raise SystemExit(f"The annotated tag {tag} must point directly to commit {commit}")
    return target["sha"], annotation["message"]


def verified_provenance(repository, image, digest, signer, ref, commit):
    # This route signs in the exact merged commit's workflow as well as building that commit.
    signer_pin = ("--signer-digest", commit) if ref == HOTFIX_REF else ()
    try:
        results = json.loads(output("gh", "attestation", "verify", f"oci://{image}@{digest}",
                                    "--bundle-from-oci", "--repo", repository, "--signer-workflow", signer,
                                    "--source-ref", ref, "--source-digest", commit, *signer_pin, "--format", "json"))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError):
        raise SystemExit(f"Build-provenance attestation verification failed at {digest}") from None
    if not isinstance(results, list):
        raise SystemExit(f"Invalid build-provenance response at {digest}")
    for result in results:
        try:
            verified = result["verificationResult"]
            certificate = verified["signature"]["certificate"]
            predicate = verified["statement"]["predicate"]
            github = predicate["buildDefinition"]["internalParameters"]["github"]
            if certificate["runnerEnvironment"] == github["runner_environment"] == "github-hosted":
                yield certificate, predicate
        except (KeyError, TypeError):
            continue


def positive_id(value):
    return type(value) is int and value > 0


def require_successful_attempt(api, repository, commit, ref, run_id, attempt):
    if not positive_id(run_id) or not positive_id(attempt):
        raise SystemExit("Invalid image workflow run or attempt")
    result = api(f"actions/runs/{run_id}/attempts/{attempt}")
    identity = (result["id"], result["run_attempt"], result["head_sha"], result["head_branch"],
                result["head_repository"]["full_name"], result["event"], result["status"], result["conclusion"])
    expected = (run_id, attempt, commit, ref.split("/", 2)[2], repository, "push", "completed", "success")
    if (identity != expected or result["path"] not in (IMAGE_WORKFLOW, f"{IMAGE_WORKFLOW}@{ref}")):
        raise SystemExit(f"Image workflow run {run_id} attempt {attempt} is not a successful push for {ref} at {commit}")


def image_job(api, commit, run_id, attempt, job_name):
    pages = api(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", "--paginate", "--slurp")
    jobs = [job for page in pages for job in page["jobs"] if job["name"] == job_name]
    if len(jobs) != 1:
        return None
    job = jobs[0]
    if (job["head_sha"], job["run_id"], job["run_attempt"]) == (commit, run_id, attempt):
        return job


def successful_steps(job, required):
    if not job or (job["status"], job["conclusion"]) != ("completed", "success"):
        return False
    steps = [step for step in job["steps"] if step["name"] in required]
    return (len(steps) == len(required)
            and {step["name"] for step in steps if step["conclusion"] == "success"} == required)


def require_successful_handoff(api, repository, commit, ref, run_id, attempt):
    require_successful_attempt(api, repository, commit, ref, run_id, attempt)
    job = image_job(api, commit, run_id, attempt, "Publish staging handoff")
    if not successful_steps(job, {HANDOFF_STEP}) or not positive_id(job["id"]):
        raise SystemExit(f"Image workflow run {run_id} attempt {attempt} did not successfully publish the handoff")
    return job["id"]


def handoff_asset_id(asset, digest):
    if (not positive_id(asset["id"]) or asset["name"] != HANDOFF_ASSET
            or asset["state"] != "uploaded" or asset["digest"] != digest):
        raise SystemExit("The uploaded handoff asset metadata does not match its bytes")
    return asset["id"]


def handoff_digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def published_handoff(api, repository, tag):
    release = api(f"releases/tags/{tag}")
    if (release["tag_name"] != tag or release["draft"] is not False or release["prerelease"] is not True
            or not positive_id(release["id"])):
        raise SystemExit(f"No published candidate handoff for {tag}")
    assets = [asset for asset in release["assets"] if asset["name"] == HANDOFF_ASSET]
    if len(assets) != 1 or not positive_id(assets[0]["id"]):
        raise SystemExit(f"Expected one published handoff asset for {tag}")
    asset_id = assets[0]["id"]
    raw = subprocess.check_output(("gh", "api", f"repos/{repository}/releases/assets/{asset_id}",
                                   "-H", "Accept: application/octet-stream"), timeout=30)
    digest = handoff_digest(raw)
    handoff_asset_id(assets[0], digest)
    return (release["id"], asset_id, digest), raw


def publication_record(repository, tag, tag_object_sha, commit, workflow_ref, run_id, run_attempt, job_id, asset):
    release_id, asset_id, asset_digest = asset
    return dict(repository=repository, tag=tag, tag_object_sha=tag_object_sha, commit=commit,
                workflow_ref=workflow_ref, run_id=run_id, run_attempt=run_attempt, job_id=job_id,
                release_id=release_id, asset_id=asset_id, asset_digest=asset_digest)


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate publication receipt field")
    return fields


def require_publication(api, repository, tag, tag_object_sha, commit, workflow_ref, run_id, attempt, asset):
    _, ref = workflow_ref.split("@", 1)
    job_id = require_successful_handoff(api, repository, commit, ref, run_id, attempt)
    expected = publication_record(repository, tag, tag_object_sha, commit, workflow_ref, run_id, attempt, job_id, asset)
    raw = subprocess.check_output(("gh", "api", f"repos/{repository}/actions/jobs/{job_id}/logs",
                                   "--allow-escape-sequences"), timeout=30)
    pattern = re.compile(LOG_TIMESTAMP + re.escape(PUBLICATION_PREFIX) + r"([ -~]+)")
    lines = [line.removesuffix("\r") for line in raw.decode("utf-8-sig").split("\n") if PUBLICATION_PREFIX in line]
    match = pattern.fullmatch(lines[0]) if len(lines) == 1 else None
    if not match:
        raise SystemExit("Expected one authenticated handoff publication receipt in the originating job log")
    try:
        receipt = json.loads(match[1], object_pairs_hook=unique_fields)
    except ValueError:
        raise SystemExit("Malformed handoff publication receipt") from None
    if receipt != expected or any(type(receipt[key]) is not type(value) for key, value in expected.items()):
        raise SystemExit("The authenticated publication receipt does not match the handoff")


def verify_source_build(api, repository, server, image, digest, signer, ref, commit, expected=None):
    """Use the issuer and predicate to bind the manifest to a successful scanned build."""
    pattern = re.escape(f"{server}/{repository}/actions/runs/") + r"([1-9][0-9]*)/attempts/([1-9][0-9]*)"
    builds = set()
    for certificate, predicate in verified_provenance(repository, image, digest, signer, ref, commit):
        try:
            invocation = predicate["runDetails"]["metadata"]["invocationId"]
            if certificate["runInvocationURI"] != invocation:
                continue
            match = re.fullmatch(pattern, invocation)
            if match:
                builds.add(tuple(map(int, match.groups())))
        except (KeyError, TypeError):
            continue
    workflow_ref = f"{signer}@{ref}"
    if expected is not None:
        pair = (expected["run_id"], expected["run_attempt"])
        if not all(map(positive_id, pair)) or expected != {
                "workflow_ref": workflow_ref, "run_id": pair[0], "run_attempt": pair[1]}:
            raise SystemExit("The handoff does not identify the protected source build")
        builds.intersection_update({pair})
    if not builds:
        raise SystemExit(f"No verified GitHub-hosted build invocation at {digest}")

    required = BUILD_STEPS | {RELEASE_STEP, "Verify the hotfix push privacy check"} if ref == HOTFIX_REF else BUILD_STEPS
    if ref == HOTFIX_REF and expected is None and len(builds) != 1:
        raise SystemExit("Expected one authenticated hotfix source build invocation")
    for run_id, attempt in sorted(builds, reverse=True):
        try:
            require_successful_attempt(api, repository, commit, ref, run_id, attempt)
        except SystemExit:
            continue
        if successful_steps(image_job(api, commit, run_id, attempt, "Build and publish image"), required):
            return {"workflow_ref": workflow_ref, "run_id": run_id, "run_attempt": attempt}
    raise SystemExit(f"No successful scanned build attempt for {digest} at {commit}")


def release_source_ref(tag, default_branch):
    if tag in {HOTFIX_VERSION, HOTFIX_CANDIDATE}:
        return HOTFIX_REF
    if tag.startswith(f"{HOTFIX_VERSION}-rc."):
        raise SystemExit("Only the prospective hotfix candidate can use this publication route")
    return f"refs/heads/{default_branch}"


def require_release_tag_event(env, signer, tag, commit):
    ref = f"refs/tags/{tag}"
    if (env["GITHUB_EVENT_NAME"], env["GITHUB_REF"], env["GITHUB_REF_PROTECTED"],
            env["GITHUB_WORKFLOW_REF"], env["GITHUB_WORKFLOW_SHA"]) != (
            "push", ref, "true", f"{signer}@{ref}", commit):
        raise SystemExit("Expected the protected hotfix tag push at the exact workflow commit")


def require_release_version(tag, commit):
    output("python3", "-I", "scripts/check_release_version.py", tag, commit)


def release_runs(api, repository, file, commit, branch, event):
    pages = api(f"actions/workflows/{file}/runs?head_sha={commit}&event={event}&per_page=100",
                "--paginate", "--slurp")
    path = f".github/workflows/{file}"
    return sorted(
        (run for page in pages for run in page["workflow_runs"]
         if (run["head_sha"], run["head_branch"], run["head_repository"]["full_name"], run["event"])
         == (commit, branch, repository, event)
         and run["path"] in (path, f"{path}@refs/heads/{branch}")),
        key=lambda run: (run["created_at"], run["id"]), reverse=True,
    )


def require_run_steps(api, run, commit, job_name, steps):
    if (run["status"], run["conclusion"]) != ("completed", "success"):
        raise SystemExit(f"{job_name} run {run['id']} did not complete successfully")
    job = image_job(api, commit, run["id"], run["run_attempt"], job_name)
    if not successful_steps(job, steps):
        raise SystemExit(f"{job_name} run {run['id']} lacks its required successful steps")


def require_release_merge(api, repository, commit):
    """Bind the hotfix to the single reviewed squash from the shipped revision."""
    branch = HOTFIX_REF.removeprefix("refs/heads/")
    encoded = quote(branch, safe="")
    rules = api(f"rules/branches/{encoded}")
    kinds = {rule["type"] for rule in rules}
    contexts = {check["context"] for rule in rules if rule["type"] == "required_status_checks"
                for check in rule["parameters"]["required_status_checks"]}
    if not {"pull_request", "non_fast_forward"}.issubset(kinds) or "ci-gate" not in contexts:
        raise SystemExit("The hotfix branch lacks required PR, fast-forward or CI protection")

    merged = api(f"git/commits/{commit}")
    if merged["sha"] != commit or [parent["sha"] for parent in merged["parents"]] != [SHIPPED_COMMIT]:
        raise SystemExit("The hotfix must be a single squash on the shipped commit")
    tree = merged["tree"]["sha"]
    pages = api(f"commits/{commit}/pulls?per_page=100", "--paginate", "--slurp")
    pulls = [pull for page in pages for pull in page
             if pull["merge_commit_sha"] == commit and pull["merged_at"]
             and (pull["base"]["ref"], pull["base"]["repo"]["full_name"]) == (branch, repository)]
    if len(pulls) != 1:
        raise SystemExit("Expected one merged pull request for the exact hotfix commit and target")
    pull = pulls[0]
    head = pull["head"]["sha"]
    if pull["head"]["repo"]["full_name"] != repository or not SHA.fullmatch(head):
        raise SystemExit("The hotfix PR head must identify a commit in the same repository")
    proposed = api(f"git/commits/{head}")
    if proposed["sha"] != head or proposed["tree"]["sha"] != tree:
        raise SystemExit("The merged hotfix tree differs from the reviewed PR head")

    shipped_tree = api(f"git/commits/{SHIPPED_COMMIT}")["tree"]["sha"]
    if release_controls(api, tree) != release_controls(api, shipped_tree):
        raise SystemExit("Hotfix qualification requires the shipped CI and privacy controls")

    require_pr_gate(api, repository, pull["number"], branch, head, pull["head"]["ref"], tree)
    return tree


def require_pr_gate(api, repository, number, branch, head, head_branch, tree):
    if not positive_id(number):
        raise SystemExit("Invalid hotfix pull request number")
    event_ref = f"refs/pull/{number}/merge"
    for run in release_runs(api, repository, "ci.yml", head, head_branch, "pull_request"):
        relations = run.get("pull_requests", [])
        workflows = run.get("referenced_workflows", [])
        references = [workflow for workflow in workflows if workflow["ref"] == event_ref]
        if not references and not any(relation["number"] == number for relation in relations):
            continue
        if relations and (len(relations) != 1 or any(
                (relation["number"], relation["head"]["sha"], relation["base"]["ref"], relation["base"]["sha"])
                != (number, head, branch, SHIPPED_COMMIT) for relation in relations)):
            raise SystemExit("The CI run association contradicts the hotfix pull request")
        # Actions can omit PR associations after merge. Its reusable workflow records the event merge object.
        if len(references) != 1 or len(workflows) != 1:
            raise SystemExit("Expected one reusable workflow reference for the hotfix pull request")
        reference, = references
        event_commit = reference["sha"]
        if not SHA.fullmatch(event_commit) or reference["path"] != (
                f"{repository}/.github/workflows/ci-tests.yml@{event_commit}"):
            raise SystemExit("The reusable workflow reference does not identify the hotfix CI workflow")
        event_merge = api(f"git/commits/{event_commit}")
        if (event_merge["sha"] != event_commit or event_merge["tree"]["sha"] != tree
                or [parent["sha"] for parent in event_merge["parents"]] != [SHIPPED_COMMIT, head]):
            raise SystemExit("The CI event merge commit does not match the reviewed hotfix tree and parents")
        require_run_steps(api, run, head, "ci-gate", {PLAN_SEAL_STEP, TRUSTED_VERDICT, REVIEW_VERDICT})
        return
    raise SystemExit("No CI run for this hotfix pull request at its reviewed head")


def release_controls(api, tree):
    result = api(f"git/trees/{tree}?recursive=1")
    if result["sha"] != tree or result["truncated"] is not False:
        raise SystemExit("Cannot establish the hotfix CI and privacy control inventory")
    permitted = {IMAGE_WORKFLOW, ".github/scripts/image_promotion.py",
                 "ci/known-failures.json", "ci/removed-tests.json"}
    return {row["path"]: (row["sha"], row["mode"]) for row in result["tree"]
            if row["type"] != "tree" and row["path"] not in permitted
            and (row["path"].startswith((".github/", "ci/")) or row["path"] in {
                "scripts/privacy_check.py", "scripts/check_release_version.py", "scripts/scan_public_image.py",
                "scripts/public_image_exceptions.json",
            })}


def require_release_privacy(api, repository, commit, *, wait=False):
    branch = HOTFIX_REF.removeprefix("refs/heads/")
    deadline = time.monotonic() + (300 if wait else 0)
    while True:
        runs = release_runs(api, repository, "push-privacy.yml", commit, branch, "push")
        if runs and runs[0]["status"] == "completed":
            require_run_steps(api, runs[0], commit, "Pushed commit privacy", {"Check every new commit"})
            return
        if time.monotonic() >= deadline:
            raise SystemExit("No completed push privacy check for the exact hotfix commit")
        time.sleep(10)


def require_strict_qualification(repository, commit, tree, run_id, attempt, gate):
    """Read the original, sealed plan and the first run's raw outcomes without CI allowances."""
    if (not positive_id(run_id) or type(attempt) is not int or attempt != 1
            or not positive_id(gate["id"]) or not successful_steps(gate, {PLAN_SEAL_STEP, TRUSTED_VERDICT})):
        raise SystemExit("Hotfix qualification requires the original full CI attempt and its sealed plan")

    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci"))
    from ci_artifacts import download
    from cut_root_measurements import unpack
    from latest_reports import validate_selected_reports
    from make_known_failures import ReportEvidence, collect_reports, digest

    log = subprocess.check_output(("gh", "api", f"repos/{repository}/actions/jobs/{gate['id']}/logs",
                                   "--allow-escape-sequences"), timeout=30)
    seal_pattern = re.compile(LOG_TIMESTAMP + r"Plan ([0-9a-f]{64}) tree=" + re.escape(tree))
    seals = [match[1] for line in log.decode("utf-8-sig").splitlines() if (match := seal_pattern.fullmatch(line))]
    with TemporaryDirectory(prefix="release-qualification-") as folder:
        root = Path(folder)
        plan_dir, reports = root / "plan", root / "reports"
        download(repository, str(run_id), {"ci-plan-1": plan_dir}, reports, "1", root, unpack)
        plan = json.loads((plan_dir / "shard-plan.json").read_bytes(), object_pairs_hook=unique_fields)
        if (seals != [digest(plan)] or plan["sha"] != commit or plan["tree"] != tree
                or plan["base_sha"] != SHIPPED_COMMIT or plan["smoke"] is not False
                or "selection" in plan or set(plan["suites"]) != {"unit", "browser"}
                or any(not suite["shards"] for suite in plan["suites"].values())):
            raise SystemExit("The original CI plan is not a sealed full suite for the exact hotfix tree")
        validate_selected_reports(plan, reports)
        evidence = ReportEvidence()
        runs = collect_reports(plan, reports, str(run_id), "1", historical_capture=True, evidence=evidence)
        if (evidence.recovered or evidence.unobserved or not runs
                or any(not run or any(outcome != "passed" for outcome in run.values()) for run in runs)):
            raise SystemExit("The original hotfix suite contains failures, errors, skips or recovered tests")


def main():
    import os
    import sys

    env = os.environ
    repository, commit = env["GITHUB_REPOSITORY"], env["GITHUB_SHA"]
    if (env["GITHUB_REF"], env["GITHUB_REF_PROTECTED"], env["GITHUB_EVENT_NAME"],
            env["GITHUB_WORKFLOW_REF"], env["GITHUB_WORKFLOW_SHA"]) != (
            HOTFIX_REF, "true", "push", f"{repository}/{IMAGE_WORKFLOW}@{HOTFIX_REF}", commit) or not SHA.fullmatch(commit):
        raise SystemExit("Expected the exact protected hotfix push workflow")

    def api(path, *args):
        return json.loads(output("gh", "api", f"repos/{repository}/{path}", *args))

    if sys.argv[1:] == ["source"]:
        with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as event_file:
            event = json.load(event_file)
        if (event["before"], event["after"], event["created"], event["deleted"], event["forced"]) != (
                SHIPPED_COMMIT, commit, False, False, False):
            raise SystemExit("Expected the protected merge push from the shipped commit")
        require_release_merge(api, repository, commit)
        require_release_version(HOTFIX_VERSION, commit)
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output_file:
            print(f"source-tag=hotfix-{commit}", file=output_file)
    elif sys.argv[1:] == ["privacy"]:
        require_release_privacy(api, repository, commit, wait=True)
    else:
        raise SystemExit("Expected the hotfix source or privacy check")


if __name__ == "__main__":
    main()
