"""Verify and promote an immutable image manifest through the release workflow."""
import json
import re
import subprocess

IMAGE_WORKFLOW = ".github/workflows/image.yml"
BUILD_STEPS = {
    "Build and scan the image",
    "Push and inspect the scanned image",
    "Push and inspect the scanned public image",
    "Attest the public image digest",
}
HANDOFF_STEP = "Verify gates, promote the image and publish the handoff"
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


def require_successful_attempt(api, repository, commit, ref, run_id, attempt):
    if not positive_id(run_id) or not positive_id(attempt):
        raise SystemExit("Invalid image workflow run or attempt")
    result = api(f"actions/runs/{run_id}/attempts/{attempt}")
    identity = (result["id"], result["run_attempt"], result["head_sha"], result["head_branch"],
                result["head_repository"]["full_name"], result["event"], result["status"], result["conclusion"])
    expected = (run_id, attempt, commit, ref.split("/", 2)[2], repository, "push", "completed", "success")
    if (identity != expected or result["path"] not in (IMAGE_WORKFLOW, f"{IMAGE_WORKFLOW}@{ref}")):
        raise SystemExit(f"Image workflow run {run_id} attempt {attempt} is not a successful push for {ref} at {commit}")


def successful_steps(api, commit, run_id, attempt, job_name, required):
    pages = api(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", "--paginate", "--slurp")
    jobs = [job for page in pages for job in page["jobs"] if job["name"] == job_name]
    if len(jobs) != 1:
        return False
    job = jobs[0]
    identity = (job["head_sha"], job["run_id"], job["run_attempt"], job["status"], job["conclusion"])
    steps = [step for step in job["steps"] if step["name"] in required]
    return (identity == (commit, run_id, attempt, "completed", "success")
            and len(steps) == len(required)
            and {step["name"] for step in steps if step["conclusion"] == "success"} == required)


def require_successful_handoff(api, repository, commit, ref, run_id, attempt):
    require_successful_attempt(api, repository, commit, ref, run_id, attempt)
    if not successful_steps(api, commit, run_id, attempt, "Publish staging handoff", {HANDOFF_STEP}):
        raise SystemExit(f"Image workflow run {run_id} attempt {attempt} did not successfully publish the handoff")


def main_build(api, repository, server, image, digest, signer, ref, commit, expected=None):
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
        raise SystemExit(f"No verified GitHub-hosted main build invocation at {digest}")

    for run_id, attempt in sorted(builds, reverse=True):
        try:
            require_successful_attempt(api, repository, commit, ref, run_id, attempt)
        except SystemExit:
            continue
        if successful_steps(api, commit, run_id, attempt, "Build and publish image", BUILD_STEPS):
            return {"workflow_ref": workflow_ref, "run_id": run_id, "run_attempt": attempt}
    raise SystemExit(f"No successful scanned main build attempt for {digest} at {commit}")
