"""Verify the pinned disposable Postgres mirror workflow and lockfile."""
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = Path("requirements/ci-postgres.lock.json")
WORKFLOW = Path(".github/workflows/ci-postgres-mirror.yml")
PINNED_UPSTREAM_POSTGRES = (
    "public.ecr.aws/docker/library/postgres@sha256:"
    "41687100ce9a867948d534c52252b4f3edaf3222fcbbc6b46b7bb5a3be4577bb"
)
IMAGE_ID = "sha256:" + "1" * 64
PUSHED_DIGEST = "sha256:" + "2" * 64
OTHER_DIGEST = "sha256:" + "3" * 64

INSPECT_QUERY = (
    r'.[0] | "\(.Os)/\(.Architecture)|\(.Id)|\(.Descriptor.digest // "")'
    r'|\((.RepoDigests // []) | join(" "))"'
)

JQ_STUB = r'''
jq() {
    "$TEST_PYTHON" -I -c '
import json
import os
from pathlib import Path
import sys

flags, query, *files = sys.argv[1:]
assert flags in ("-er", "-r"), f"unexpected jq flags: {flags}"
data = json.loads(Path(files[0]).read_bytes()) if files else json.load(sys.stdin)
if query == ".schema":
    value = data["schema"]
elif query == ".postgres | strings":
    value = data["postgres"]
    assert isinstance(value, str)
elif query == os.environ["EXPECTED_INSPECT_QUERY"]:
    item = data[0]
    descriptor = (item.get("Descriptor") or {}).get("digest") or ""
    digests = " ".join(item.get("RepoDigests") or [])
    os_name, arch, img_id = item["Os"], item["Architecture"], item["Id"]
    value = f"{os_name}/{arch}|{img_id}|{descriptor}|{digests}"
elif query == ".config.digest // empty":
    value = (data.get("config") or {}).get("digest") or ""
    if not value:
        sys.exit(0)
else:
    raise AssertionError(f"unexpected jq query: {query}")
print(value)
' "$@"
}
'''


def load_lock():
    return json.loads((ROOT / MANIFEST).read_bytes())


@pytest.fixture
def workflow():
    return yaml.load((ROOT / WORKFLOW).read_bytes(), Loader=yaml.BaseLoader)


def test_lock_pins_the_expected_upstream_postgres_digest():
    lock = load_lock()
    assert lock["schema"] == 1
    assert lock["postgres"] == PINNED_UPSTREAM_POSTGRES
    assert re.fullmatch(
        r"public\.ecr\.aws/docker/library/postgres@sha256:[a-f0-9]{64}",
        lock["postgres"],
    )


def test_postgres_mirror_files_are_decoupled_from_browser_toolchain_lock(tmp_path):
    mirror_paths = {MANIFEST.as_posix(), WORKFLOW.as_posix()}

    toolchain_workflow = yaml.load(
        (ROOT / ".github/workflows/ci-toolchain.yml").read_bytes(), Loader=yaml.BaseLoader
    )
    assert mirror_paths.isdisjoint(toolchain_workflow["on"]["pull_request"]["paths"])
    assert mirror_paths.isdisjoint(toolchain_workflow["on"]["push"]["paths"])

    spec = spec_from_file_location("ci_toolchain_static", ROOT / ".github/scripts/ci_toolchain_static.py")
    static_mod = module_from_spec(spec)
    spec.loader.exec_module(static_mod)
    assert mirror_paths.isdisjoint(static_mod.INPUTS)

    ci_tests = (ROOT / ".github/workflows/ci-tests.yml").read_text(encoding="utf-8")
    for path in mirror_paths:
        assert path not in ci_tests

    script = (ROOT / ".github/scripts/ci_toolchain.sh").read_text(encoding="utf-8")
    for path in mirror_paths:
        assert path not in script
        assert Path(path).name not in script

    for rel in toolchain_workflow["on"]["push"]["paths"]:
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dest)
    for rel in mirror_paths:
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dest)

    prefixes = ("recipe=", "locks=(", "build_files=(", "context_files=(", "lock_digest=")
    command = "\n".join(line for line in script.splitlines() if line.startswith(prefixes))
    shell = ["bash", "-euo", "pipefail", "-c", command + '\nprintf "%s\\n" "$lock_digest"']
    before = subprocess.check_output(shell, cwd=tmp_path, text=True, timeout=5)
    for rel in mirror_paths:
        (tmp_path / rel).write_bytes(b"mutated mirror input\n")
    after = subprocess.check_output(shell, cwd=tmp_path, text=True, timeout=5)
    assert after == before


def test_postgres_mirror_files_require_independent_review():
    sys.path.insert(0, str(ROOT / ".github/scripts"))
    import working_policy as policy

    for path in (MANIFEST.as_posix(), WORKFLOW.as_posix()):
        assert policy.review_required([path]), path


def test_postgres_validation_is_hosted_bounded_and_read_only_on_pull_requests(workflow):
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["on"]) == {"pull_request", "push"}
    assert workflow["on"]["push"]["branches"] == ["main"]
    assert workflow["on"]["pull_request"]["paths"] == [WORKFLOW.as_posix(), MANIFEST.as_posix()]
    assert workflow["on"]["push"]["paths"] == workflow["on"]["pull_request"]["paths"]
    assert workflow["concurrency"] == {
        "group": "ci-postgres-mirror-${{ github.event_name == 'pull_request' && github.ref || github.run_id }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }

    job = workflow["jobs"]["validate-postgres"]
    assert "permissions" not in job
    assert job["if"] == "github.event_name == 'pull_request'"
    assert job["runs-on"] == "ubuntu-24.04"
    assert int(job["timeout-minutes"]) <= 10
    assert job["timeout-minutes"] == "10"

    hosted, checkout, verify = job["steps"]
    assert hosted["env"] == {"HOSTED_KIND": "${{ runner.environment }}"}
    assert 'test "$HOSTED_KIND" = "github-hosted"' in hosted["run"]
    assert re.fullmatch(r"actions/checkout@[a-f0-9]{40}", checkout["uses"])
    assert checkout["with"] == {
        "persist-credentials": "false",
        "submodules": "false",
        "lfs": "false",
    }
    assert verify["id"] == "postgres"
    assert verify == workflow["jobs"]["publish-postgres"]["steps"][2]


@pytest.mark.parametrize("pull_failures", [0, 1, 2, 3])
def test_postgres_verify_retries_pull_up_to_three_times(tmp_path, workflow, pull_failures):
    (tmp_path / MANIFEST).parent.mkdir(parents=True)
    (tmp_path / MANIFEST).write_text(json.dumps(load_lock()), encoding="utf-8")
    verify = workflow["jobs"]["validate-postgres"]["steps"][2]
    output = tmp_path / "output"
    pulls_file = tmp_path / "pulls"
    delays_file = tmp_path / "delays"
    runs_file = tmp_path / "runs"
    env = os.environ | {
        "TEST_PYTHON": sys.executable,
        "EXPECTED_INSPECT_QUERY": INSPECT_QUERY,
        "GITHUB_OUTPUT": str(output),
        "PULL_FAILURES": str(pull_failures),
        "PULLS_FILE": str(pulls_file),
        "DELAYS_FILE": str(delays_file),
        "RUNS_FILE": str(runs_file),
        "IMAGE_ID": IMAGE_ID,
        "UPSTREAM": PINNED_UPSTREAM_POSTGRES,
    }
    stubs = JQ_STUB + '''
function sleep { printf '%s\n' "$1" >> "$DELAYS_FILE"; }
docker() {
    case "$1" in
        pull)
            test "$*" = "pull --quiet --platform linux/amd64 $UPSTREAM" || return 1
            echo pull >> "$PULLS_FILE"
            count=$(wc -l < "$PULLS_FILE")
            [ "$count" -gt "$PULL_FAILURES" ] ;;
        image)
            if [ "$*" = "image inspect $UPSTREAM" ]; then
                printf '[{"Os":"linux","Architecture":"amd64","Id":"%s","RepoDigests":["%s"]}]\n' "$IMAGE_ID" "$UPSTREAM"
            elif [ "$*" = "image inspect --format {{.Id}} $UPSTREAM" ]; then
                printf '%s\n' "$IMAGE_ID"
            else
                return 1
            fi ;;
        run)
            printf '%s\n' "$*" >> "$RUNS_FILE" ;;
        *) return 1 ;;
    esac
}
'''
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", stubs + verify["run"]],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10,
    )
    recovered = pull_failures < 3
    assert result.returncode == (0 if recovered else 1), result.stdout + result.stderr
    assert pulls_file.read_text(encoding="utf-8").splitlines() == ["pull"] * min(pull_failures + 1, 3)
    delays = delays_file.read_text(encoding="utf-8").splitlines() if delays_file.exists() else []
    assert delays == ["2", "4"][:min(pull_failures, 2)]
    if recovered:
        assert runs_file.read_text(encoding="utf-8").splitlines() == [
            f"run --rm --network none --entrypoint postgres {IMAGE_ID} --version",
            f"run --rm --network none --entrypoint pg_isready {IMAGE_ID} --version",
        ]
        assert output.read_text(encoding="utf-8").splitlines() == [
            f"upstream={PINNED_UPSTREAM_POSTGRES}",
            f"upstream_digest={PINNED_UPSTREAM_POSTGRES.split('@sha256:', 1)[1]}",
            f"image_id={IMAGE_ID}",
            "descriptor_digest=",
        ]
    else:
        assert not output.exists()


def test_postgres_verify_accepts_matching_containerd_descriptor(tmp_path, workflow):
    (tmp_path / MANIFEST).parent.mkdir(parents=True)
    (tmp_path / MANIFEST).write_text(json.dumps(load_lock()), encoding="utf-8")
    verify = workflow["jobs"]["validate-postgres"]["steps"][2]
    output = tmp_path / "output"
    env = os.environ | {
        "TEST_PYTHON": sys.executable,
        "EXPECTED_INSPECT_QUERY": INSPECT_QUERY,
        "GITHUB_OUTPUT": str(output),
        "IMAGE_ID": PUSHED_DIGEST,
        "UPSTREAM": PINNED_UPSTREAM_POSTGRES,
    }
    stubs = JQ_STUB + '''
docker() {
    case "$1" in
        pull|run) return 0 ;;
        image)
            if [ "$*" = "image inspect $UPSTREAM" ]; then
                printf '[{"Os":"linux","Architecture":"amd64","Id":"%s","Descriptor":{"digest":"%s"},"RepoDigests":["%s"]}]\n' \
                    "$IMAGE_ID" "$IMAGE_ID" "$UPSTREAM"
            elif [ "$*" = "image inspect --format {{.Id}} $UPSTREAM" ]; then
                printf '%s\n' "$IMAGE_ID"
            else
                return 1
            fi ;;
        *) return 1 ;;
    esac
}
'''
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", stubs + verify["run"]],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output.read_text(encoding="utf-8").splitlines() == [
        f"upstream={PINNED_UPSTREAM_POSTGRES}",
        f"upstream_digest={PINNED_UPSTREAM_POSTGRES.split('@sha256:', 1)[1]}",
        f"image_id={PUSHED_DIGEST}",
        f"descriptor_digest={PUSHED_DIGEST}",
    ]


@pytest.mark.parametrize("failure_mode", [
    "wrong_schema",
    "unpinned_upstream",
    "wrong_registry",
    "wrong_platform",
    "descriptor_mismatch",
    "missing_repo_digest",
    "image_id_moved",
    "postgres_smoke_failed",
    "pg_isready_smoke_failed",
])
def test_postgres_verify_fails_closed_on_mismatched_inputs_or_image(tmp_path, workflow, failure_mode):
    lock = load_lock()
    if failure_mode == "wrong_schema":
        lock["schema"] = 2
    elif failure_mode == "unpinned_upstream":
        lock["postgres"] = "public.ecr.aws/docker/library/postgres:16"
    elif failure_mode == "wrong_registry":
        lock["postgres"] = "docker.io/library/postgres@sha256:" + "a" * 64
    (tmp_path / MANIFEST).parent.mkdir(parents=True)
    (tmp_path / MANIFEST).write_text(json.dumps(lock), encoding="utf-8")

    verify = workflow["jobs"]["validate-postgres"]["steps"][2]
    output = tmp_path / "output"
    env = os.environ | {
        "TEST_PYTHON": sys.executable,
        "EXPECTED_INSPECT_QUERY": INSPECT_QUERY,
        "GITHUB_OUTPUT": str(output),
        "FAILURE_MODE": failure_mode,
        "IMAGE_ID": IMAGE_ID,
        "OTHER_DIGEST": OTHER_DIGEST,
        "UPSTREAM": lock["postgres"],
    }
    stubs = JQ_STUB + '''
docker() {
    case "$1" in
        pull) return 0 ;;
        image)
            if [ "$4" = "{{.Id}}" ]; then
                if [ "$FAILURE_MODE" = image_id_moved ]; then
                    printf '%s\n' "$OTHER_DIGEST"
                else
                    printf '%s\n' "$IMAGE_ID"
                fi
            else
                arch=amd64
                digests="$UPSTREAM"
                descriptor=''
                if [ "$FAILURE_MODE" = wrong_platform ]; then arch=arm64; fi
                if [ "$FAILURE_MODE" = descriptor_mismatch ]; then
                    descriptor=$(printf ',"Descriptor":{"digest":"%s"}' "$OTHER_DIGEST")
                fi
                if [ "$FAILURE_MODE" = missing_repo_digest ]; then
                    digests="public.ecr.aws/docker/library/postgres@$OTHER_DIGEST"
                fi
                printf '[{"Os":"linux","Architecture":"%s","Id":"%s"%s,"RepoDigests":["%s"]}]\n' \
                    "$arch" "$IMAGE_ID" "$descriptor" "$digests"
            fi ;;
        run)
            if [ "$FAILURE_MODE" = postgres_smoke_failed ] && [ "$6" = postgres ]; then return 1; fi
            if [ "$FAILURE_MODE" = pg_isready_smoke_failed ] && [ "$6" = pg_isready ]; then return 1; fi
            return 0 ;;
        *) return 1 ;;
    esac
}
'''
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", stubs + verify["run"]],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert not output.exists()


@pytest.mark.parametrize("case", [
    "ok",
    "ok_containerd_descriptor",
    "config_mismatch",
    "containerd_digest_mismatch",
    "descriptor_id_mismatch",
    "upstream_digest_mismatch",
    "push_failed",
    "malformed_pushed_digest",
])
def test_postgres_publication_verifies_digest_and_attests_provenance(tmp_path, workflow, case):
    job = workflow["jobs"]["publish-postgres"]
    assert job["if"] == (
        "github.event_name == 'push' && github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
    )
    assert job["runs-on"] == "ubuntu-24.04"
    assert int(job["timeout-minutes"]) <= 10
    assert job["timeout-minutes"] == "10"
    assert job["permissions"] == {
        "contents": "read",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }

    hosted, checkout, verify, login, publish, attest = job["steps"]
    assert hosted == workflow["jobs"]["validate-postgres"]["steps"][0]
    assert checkout == workflow["jobs"]["validate-postgres"]["steps"][1]
    assert verify == workflow["jobs"]["validate-postgres"]["steps"][2]
    assert re.fullmatch(r"docker/login-action@[a-f0-9]{40}", login["uses"])
    assert login["with"]["registry"] == "ghcr.io"
    assert publish["id"] == "publish"
    assert publish["env"] == {
        "UPSTREAM_IMAGE": "${{ steps.postgres.outputs.upstream }}",
        "UPSTREAM_DIGEST": "${{ steps.postgres.outputs.upstream_digest }}",
        "IMAGE_ID": "${{ steps.postgres.outputs.image_id }}",
        "DESCRIPTOR_DIGEST": "${{ steps.postgres.outputs.descriptor_digest }}",
    }
    assert re.fullmatch(r"actions/attest-build-provenance@[a-f0-9]{40}", attest["uses"])
    assert attest["with"] == {
        "subject-name": "${{ steps.publish.outputs.image }}",
        "subject-digest": "${{ steps.publish.outputs.digest }}",
        "push-to-registry": "true",
        "create-storage-record": "false",
    }

    upstream_digest = PINNED_UPSTREAM_POSTGRES.split("@sha256:", 1)[1]
    image = "ghcr.io/example/repo-public"
    sha = "3" * 40
    expected_tag = f"{image}:ci-postgres-{upstream_digest[:16]}-{sha[:12]}"
    output = tmp_path / "output"
    summary = tmp_path / "summary"

    image_id = PUSHED_DIGEST if case == "ok_containerd_descriptor" else IMAGE_ID
    descriptor = ""
    if case == "ok_containerd_descriptor":
        descriptor = PUSHED_DIGEST
    elif case == "containerd_digest_mismatch":
        descriptor = IMAGE_ID
    elif case == "descriptor_id_mismatch":
        descriptor = OTHER_DIGEST

    raw_manifest = '{"manifests":[]}' if case in {"ok_containerd_descriptor", "containerd_digest_mismatch"} else (
        json.dumps({"config": {"digest": OTHER_DIGEST if case == "config_mismatch" else image_id}})
    )
    env = os.environ | {
        "TEST_PYTHON": sys.executable,
        "EXPECTED_INSPECT_QUERY": INSPECT_QUERY,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_SHA": sha,
        "GITHUB_REPOSITORY": "Example/Repo",
        "UPSTREAM_IMAGE": PINNED_UPSTREAM_POSTGRES,
        "UPSTREAM_DIGEST": ("0" * 64) if case == "upstream_digest_mismatch" else upstream_digest,
        "IMAGE_ID": image_id,
        "DESCRIPTOR_DIGEST": descriptor,
        "EXPECTED_TAG": expected_tag,
        "PUSHED_DIGEST": "not-a-digest" if case == "malformed_pushed_digest" else PUSHED_DIGEST,
        "RAW_MANIFEST": raw_manifest,
        "PUSH_FAILED": "1" if case == "push_failed" else "0",
    }
    stubs = JQ_STUB + '''
docker() {
    case "$1" in
        tag) test "$*" = "tag $IMAGE_ID $EXPECTED_TAG" ;;
        push)
            test "$2" = "$EXPECTED_TAG" || return 1
            if [ "$PUSH_FAILED" = 1 ]; then return 1; fi
            printf '%s: digest: %s size: 1\n' "$tag" "$PUSHED_DIGEST" ;;
        buildx)
            test "$*" = "buildx imagetools inspect --raw $image@$PUSHED_DIGEST" || return 1
            printf '%s\n' "$RAW_MANIFEST" ;;
        *) return 1 ;;
    esac
}
'''
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", stubs + publish["run"]],
        env=env, capture_output=True, text=True, timeout=10,
    )
    if case in {"ok", "ok_containerd_descriptor"}:
        assert result.returncode == 0, result.stdout + result.stderr
        assert output.read_text(encoding="utf-8").splitlines() == [
            f"image={image}",
            f"digest={PUSHED_DIGEST}",
        ]
        assert summary.read_text(encoding="utf-8") == (
            f"CI Postgres mirror `{image}@{PUSHED_DIGEST}` from `{PINNED_UPSTREAM_POSTGRES}`\n"
        )
    else:
        assert result.returncode != 0
        assert not output.exists()
        assert not summary.exists()
