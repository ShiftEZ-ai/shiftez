"""Verify and promote an immutable image manifest through the release workflow."""
import hashlib
import json
import re
import subprocess
from urllib.parse import quote

from ci_settings import BRANCH_WORKFLOW, CI_WORKFLOW, NIGHTLY_TITLE

IMAGE_WORKFLOW = ".github/workflows/image.yml"
TRUSTED_VERDICT_STEP = "Trusted source/node/canary/allowance verdict"
REVIEW_VERDICT_STEP = "Verify independent critical review verdict"
MERGE_REUSE_STEP = "Verify reused merge-group reports"
RELEASE_REUSE_STEP = "Verify reused release pull-request evidence"
RELEASE_REUSE_PREFIX = "RELEASE_REUSE_RECEIPT_V1 "
BUILD_STEPS = {
    "Build and scan the image",
    "Push and inspect the scanned image",
    "Push and inspect the scanned public image",
    "Attest the public image digest",
}
HANDOFF_STEP = "Verify gates, promote the image and publish the handoff"
HANDOFF_ASSET = "handoff.json"
PUBLICATION_PREFIX = "HANDOFF_PUBLICATION_V1 "
LOG_TIMESTAMP = r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z )?"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
SHA = re.compile(r"[0-9a-f]{40}")
HEX64 = re.compile(r"[0-9a-f]{64}")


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
    try:
        results = json.loads(output("gh", "attestation", "verify", f"oci://{image}@{digest}",
                                    "--bundle-from-oci", "--repo", repository, "--signer-workflow", signer,
                                    "--source-ref", ref, "--source-digest", commit, "--format", "json"))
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


def require_build_run(api, repository, commit, ref, run_id, attempt, *, publishing=False):
    if not positive_id(run_id) or not positive_id(attempt):
        raise SystemExit("Invalid image workflow run or attempt")
    result = api(f"actions/runs/{run_id}/attempts/{attempt}")
    identity = (result["id"], result["run_attempt"], result["head_sha"], result["head_branch"],
                result["head_repository"]["full_name"], result["event"], result["status"], result["conclusion"])
    status = ("in_progress", None) if publishing else ("completed", "success")
    expected = (run_id, attempt, commit, ref.split("/", 2)[2], repository, "push", *status)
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
    require_build_run(api, repository, commit, ref, run_id, attempt)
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


def verified_build(api, repository, server, image, digest, signer, ref, commit, expected=None, *, publishing=False):
    """Use the issuer and predicate to bind the manifest to a successful scanned build."""
    if publishing and (expected is None or not ref.startswith("refs/tags/")):
        raise SystemExit("Only the current candidate build can be in progress")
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

    for run_id, attempt in sorted(builds, reverse=True):
        try:
            require_build_run(api, repository, commit, ref, run_id, attempt, publishing=publishing)
        except SystemExit:
            continue
        job = "Build hotfix image" if ref.startswith("refs/tags/") else "Build and publish image"
        if successful_steps(image_job(api, commit, run_id, attempt, job), BUILD_STEPS):
            return {"workflow_ref": workflow_ref, "run_id": run_id, "run_attempt": attempt}
    raise SystemExit(f"No successful scanned build attempt for {digest} at {commit}")


def candidate_source(api, repository, default, tag, commit, ci_branch, run_id):
    """Only the first candidate push on a protected release-only commit may build."""
    comparison = api(f"compare/{quote(default, safe='')}...{commit}?per_page=1")
    if comparison["status"] in ("identical", "behind"):
        return f"refs/heads/{default}"
    version = tag.split("-rc.")[0]
    release = "release/" + version
    if comparison["status"] not in ("ahead", "diverged") or ci_branch != release:
        raise SystemExit("No eligible release-only commit")
    branch = api(f"branches/{quote(release, safe='')}")
    if branch["protected"] is not True or branch["name"] != release or branch["commit"]["sha"] != commit:
        raise SystemExit("Expected the protected release branch tip")

    # Never infer absence from a registry or provenance failure. Require complete push history
    # including this event, so concurrent candidates agree on the single originating run.
    pages = api(f"actions/workflows/image.yml/runs?event=push&head_sha={commit}&per_page=100",
                "--paginate", "--slurp")
    runs = [run for page in pages for run in page["workflow_runs"]]
    if (not runs or any(page["total_count"] != len(runs) for page in pages)
            or len({run["id"] for run in runs}) != len(runs)
            or len({run["head_branch"] for run in runs}) != len(runs)
            or not any((run["id"], run["head_branch"]) == (run_id, tag) for run in runs)
            or any(not positive_id(run["id"]) or run["event"] != "push" or run["head_sha"] != commit
                   or run["head_repository"]["full_name"] != repository or run["path"] != IMAGE_WORKFLOW
                   for run in runs)):
        raise SystemExit("Incomplete image push history")
    if any(run["head_branch"] == default for run in runs):
        return f"refs/heads/{default}"
    origin = min(runs, key=lambda run: run["id"])["head_branch"]
    if not re.fullmatch(re.escape(version) + r"-rc\.(?:0|[1-9][0-9]*)", origin):
        raise SystemExit("Unexpected originating image push")
    # Immutable annotated tags outlive Actions history. A missing run is not permission to rebuild.
    refs = output("git", "ls-remote", "--tags", "origin", "refs/tags/v*-rc.*")
    peeled = {ref.removeprefix("refs/tags/").removesuffix("^{}")
              for sha, ref in (row.split("\t") for row in refs.splitlines()) if sha == commit}
    if tag not in peeled or origin not in peeled or not peeled <= {run["head_branch"] for run in runs}:
        raise SystemExit("Candidate tags differ from image push history")
    return f"refs/tags/{origin}"


def verified_candidate(api, repository, server, default, signer, primary_image, public_image, candidate, commit,
                       digest=None):
    """Authenticate a previously published handoff before reusing its exact manifest."""
    try:
        asset, raw = published_handoff(api, repository, candidate)
        record = json.loads(raw, object_pairs_hook=unique_fields)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
        raise SystemExit(f"Could not read the published candidate handoff for {candidate}") from None
    if type(record["schema_version"]) is not int or record["schema_version"] != 2:
        raise SystemExit("The candidate handoff lacks authenticated publication evidence")
    if (record["tag"], record["image_repository"], record["commit"]) != (candidate, public_image, commit):
        raise SystemExit(f"The {candidate} handoff does not identify the candidate image for commit {commit}")
    if digest is None:
        digest = record["digest"]
    if not DIGEST.fullmatch(digest) or record["digest"] != digest:
        raise SystemExit(f"The {candidate} handoff digest differs from the qualified digest")

    candidate_ref = f"refs/tags/{candidate}"
    source_ref = record["attestation"]["signer_ref"]
    version = candidate.split("-rc.")[0]
    if source_ref != f"refs/heads/{default}":
        if not re.fullmatch(rf"refs/tags/{re.escape(version)}-rc\.(?:0|[1-9][0-9]*)", source_ref):
            raise SystemExit("Unexpected candidate build ref")
        if source_ref != candidate_ref:
            annotated_tag(api, source_ref.removeprefix("refs/tags/"), commit)
    tag_object_sha, _ = annotated_tag(api, candidate, commit)
    workflow_ref = f"{signer}@{candidate_ref}"
    if (record["tag_object_sha"], record["source_repository"], record["workflow_path"],
            record["workflow_ref"], record["attestation"]) != (
            tag_object_sha, repository, signer.removeprefix(repository + "/"), workflow_ref,
            {"signer_workflow": signer, "signer_ref": source_ref}):
        raise SystemExit("The handoff does not bind the candidate and build identities")
    source_build = record["source_build"]
    if (not isinstance(source_build, dict) or source_build.get("workflow_ref") != f"{signer}@{source_ref}"
            or (source_ref == candidate_ref and (source_build.get("run_id"), source_build.get("run_attempt"))
                != (record["run_id"], record["run_attempt"]))):
        raise SystemExit("The handoff does not identify the protected source build")
    require_publication(api, repository, candidate, tag_object_sha, commit, workflow_ref,
                        record["run_id"], record["run_attempt"], asset)
    verified_build(api, repository, server, public_image, digest, signer, source_ref, commit, expected=source_build)
    readback(primary_image, public_image, candidate, digest)
    return digest, source_build


def branch_gate_name(run):
    """GitHub prefixes a reusable workflow's job with the calling job name."""
    if run.get("path") == CI_WORKFLOW and run.get("event") == "workflow_dispatch":
        return "ci-gate-branch"
    if run.get("path") != BRANCH_WORKFLOW:
        return None
    if run.get("event") == "schedule" and run.get("display_title") == NIGHTLY_TITLE:
        return "Main browser sweep / ci-gate"
    if run.get("event") == "push" and str(run.get("head_branch") or "").startswith("release/"):
        return "Release CI / ci-gate-branch"
    return None


def verify_ci_gate(api, repository, commit, ci, gate):
    """Require a passing full-suite verdict, or a verified identical-tree release/* PR reuse receipt."""
    refusal = ("The candidate needs a full-suite CI run at the exact tag commit. "
               "Run CI on its protected branch before tagging.")
    expected = branch_gate_name(ci)
    if not expected or gate.get("name") != expected:
        raise SystemExit(refusal)
    steps = {step["name"]: step["conclusion"] for step in gate.get("steps", [])}
    if steps.get(MERGE_REUSE_STEP) not in (None, "skipped"):
        raise SystemExit(refusal)
    if (steps.get(TRUSTED_VERDICT_STEP) == "success"
            and steps.get(RELEASE_REUSE_STEP) in (None, "skipped")):
        return
    if (ci.get("event") != "push"
            or not str(ci.get("head_branch") or "").startswith("release/")
            or steps.get(TRUSTED_VERDICT_STEP) not in (None, "skipped")
            or steps.get(RELEASE_REUSE_STEP) != "success"
            or not positive_id(gate.get("id"))):
        raise SystemExit(refusal)

    raw = subprocess.check_output(("gh", "api", f"repos/{repository}/actions/jobs/{gate['id']}/logs",
                                   "--allow-escape-sequences"), timeout=30)
    pattern = re.compile(LOG_TIMESTAMP + re.escape(RELEASE_REUSE_PREFIX) + r"([ -~]+)")
    lines = [line.removesuffix("\r") for line in raw.decode("utf-8-sig").split("\n")
             if RELEASE_REUSE_PREFIX in line]
    match = pattern.fullmatch(lines[0]) if len(lines) == 1 else None
    if not match:
        raise SystemExit(refusal)
    try:
        receipt = json.loads(match[1], object_pairs_hook=unique_fields)
    except ValueError:
        raise SystemExit(refusal) from None

    required_keys = {
        "schema", "mode", "repository", "branch", "push_sha", "push_tree", "base_sha",
        "push_run_id", "push_run_attempt", "reused_pr_run_id", "reused_pr_run_attempt",
        "reused_pr_gate_job_id", "reused_pr_head_sha", "reused_pr_sha", "reused_pr_plan_sha256",
        "trusted_controls_sha256", "workflow_controls_sha256", "release_controls_sha256",
    }
    if (not isinstance(receipt, dict) or set(receipt) != required_keys
            or type(receipt["schema"]) is not int or receipt["schema"] != 1
            or receipt["mode"] != "release-pr-identical-tree-reuse"
            or receipt["repository"] != repository
            or receipt["branch"] != ci["head_branch"]
            or receipt["push_sha"] != commit
            or type(receipt["push_run_id"]) is not int or receipt["push_run_id"] != ci["id"]
            or type(receipt["push_run_attempt"]) is not int or receipt["push_run_attempt"] != ci["run_attempt"]
            or not positive_id(receipt["reused_pr_run_id"])
            or type(receipt["reused_pr_run_attempt"]) is not int or receipt["reused_pr_run_attempt"] != 1
            or not positive_id(receipt["reused_pr_gate_job_id"])
            or any(not isinstance(receipt[k], str) or not SHA.fullmatch(receipt[k])
                   for k in ("push_tree", "base_sha", "reused_pr_head_sha", "reused_pr_sha"))
            or any(not isinstance(receipt[k], str) or not HEX64.fullmatch(receipt[k])
                   for k in ("reused_pr_plan_sha256", "trusted_controls_sha256",
                             "workflow_controls_sha256", "release_controls_sha256"))):
        raise SystemExit(refusal)

    git_commit = api(f"git/commits/{commit}")
    if not isinstance(git_commit, dict) or (git_commit.get("tree") or {}).get("sha") != receipt["push_tree"]:
        raise SystemExit(refusal)

    pr_run_id = receipt["reused_pr_run_id"]
    pr_head_sha = receipt["reused_pr_head_sha"]
    pr_run = api(f"actions/runs/{pr_run_id}/attempts/1")
    if (not isinstance(pr_run, dict)
            or pr_run.get("id") != pr_run_id
            or pr_run.get("run_attempt") != 1
            or pr_run.get("event") != "pull_request"
            or pr_run.get("status") != "completed"
            or pr_run.get("conclusion") != "success"
            or pr_run.get("head_sha") != pr_head_sha
            or (pr_run.get("repository") or {}).get("full_name") != repository
            or (pr_run.get("head_repository") or {}).get("full_name") != repository
            or pr_run.get("path") != CI_WORKFLOW):
        raise SystemExit(refusal)

    pr_pages = api(f"actions/runs/{pr_run_id}/attempts/1/jobs?per_page=100", "--paginate", "--slurp")
    pr_gates = [job for page in pr_pages for job in page["jobs"] if job["name"] == "ci-gate"]
    if (len(pr_gates) != 1
            or pr_gates[0].get("id") != receipt["reused_pr_gate_job_id"]
            or pr_gates[0].get("head_sha") != pr_head_sha
            or pr_gates[0].get("run_id") != pr_run_id
            or pr_gates[0].get("run_attempt") != 1
            or (pr_gates[0].get("status"), pr_gates[0].get("conclusion")) != ("completed", "success")):
        raise SystemExit(refusal)

    pr_steps = {step["name"]: step["conclusion"] for step in pr_gates[0].get("steps", [])}
    if (pr_steps.get(TRUSTED_VERDICT_STEP) != "success"
            or pr_steps.get(REVIEW_VERDICT_STEP) != "success"
            or pr_steps.get(MERGE_REUSE_STEP) not in (None, "skipped")
            or pr_steps.get(RELEASE_REUSE_STEP) not in (None, "skipped")):
        raise SystemExit(refusal)
