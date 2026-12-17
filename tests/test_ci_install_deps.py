from contextlib import suppress
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import tomllib

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

# These harnesses parse fixture JSON even when ci-core has no jq binary.
JQ_STUB = '''
jq() {
    python -I -c '
import json
from pathlib import Path
import sys

flags, query, *files = sys.argv[1:]
assert flags == "-er"
group, key = {
    (".scanner.url | strings", 1): ("scanner", "url"),
    (".scanner.sha256 | strings", 1): ("scanner", "sha256"),
    (".config.digest", 0): ("config", "digest"),
}[query, len(files)]
data = json.loads(Path(files[0]).read_bytes()) if files else json.load(sys.stdin)
value = data[group][key]
assert isinstance(value, str)
print(value)
' "$@"
}
'''


def test_toolchain_build_is_lock_triggered_and_read_only_on_pull_requests():
    workflow = yaml.load((ROOT / ".github/workflows/ci-toolchain.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    inputs = workflow["on"]["pull_request"]["paths"]
    assert inputs == workflow["on"]["push"]["paths"]
    script = (ROOT / ".github/scripts/ci_toolchain.sh").read_text(encoding="utf-8")
    arrays = {name: next(line.removeprefix(f"{name}=(").removesuffix(")").split()
                         for line in script.splitlines() if line.startswith(f"{name}=("))
              for name in ("locks", "context_files", "build_files")}
    assert set(arrays["context_files"]) == {
        "package.json", "package-lock.json", ".github/scripts/hosted_ci.py", ".github/scripts/ci_toolchain_inputs.py",
    }
    assert set(arrays["build_files"]) == {
        ".github/scripts/ci_toolchain.sh", ".github/workflows/ci-toolchain.yml", ".github/ci-toolchain-trivy-ignore.yaml",
    }
    assert "ci-toolchain.lock.json" in arrays["locks"]
    assert set(inputs) == {"infra/ci-toolchain.Dockerfile", *arrays["context_files"], *arrays["build_files"],
                           *(f"requirements/{name}" for name in arrays["locks"])}
    for name in arrays["locks"]:
        if name.endswith(".lock"):
            for line in (ROOT / "requirements" / name).read_text(encoding="utf-8").splitlines():
                if line.startswith(("-r ", "-c ")):
                    assert line[3:] in arrays["locks"], f"{name} includes {line[3:]}"
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow["jobs"]["validate"]
    assert workflow["jobs"]["validate"]["if"] == "github.event_name == 'pull_request'"
    assert workflow["jobs"]["publish"]["if"].startswith("github.event_name == 'push' && ")
    manifest = json.loads((ROOT / "requirements/ci-toolchain.lock.json").read_bytes())
    recipe = (ROOT / "infra/ci-toolchain.Dockerfile").read_bytes().replace(b"\r\n", b"\n")
    assert manifest["recipe_sha256"] == sha256(recipe).hexdigest()


def test_toolchain_real_lock_has_full_sha256_digests():
    lock = json.loads((ROOT / "requirements/ci-toolchain.lock.json").read_bytes())
    _, separator, base_digest = lock["base"].rpartition("@sha256:")
    assert separator
    digests = {"base image": base_digest, "recipe": lock["recipe_sha256"], "scanner": lock["scanner"]["sha256"]}
    digests.update({row["suite"]: row["inrelease_sha256"] for row in lock["apt"]["sources"]})
    digests.update({row["name"]: row["sha256"] for row in lock["browser"]["archives"]})
    for label, digest in digests.items():
        assert re.fullmatch(r"[a-f0-9]{64}", digest), f"Unexpected SHA-256 for {label}"


@pytest.fixture
def toolchain_installer():
    spec = spec_from_file_location("ci_toolchain_inputs", ROOT / ".github/scripts/ci_toolchain_inputs.py")
    installer = module_from_spec(spec)
    spec.loader.exec_module(installer)
    return installer


@pytest.mark.parametrize("malformed", [False, True])
def test_toolchain_refuses_unverified_apt_indexes(toolchain_installer, monkeypatch, malformed):
    commands = []

    def run(args, **kwargs):
        commands.append(args[-1])
        lists = next(arg.removeprefix("Dir::State::lists=") for arg in args if arg.startswith("Dir::State::lists="))
        (Path(lists) / "debian_InRelease").write_bytes(b"different signed index")

    monkeypatch.setattr(toolchain_installer.subprocess, "run", run)
    apt = json.loads((ROOT / "requirements/ci-toolchain.lock.json").read_bytes())["apt"]
    if malformed:
        apt["sources"][-1]["inrelease_sha256"] = "a" * 62
    with pytest.raises(ValueError, match="Invalid SHA-256" if malformed else "signed snapshot lock"):
        toolchain_installer.install_system(apt)
    assert commands == ([] if malformed else ["update"])


@pytest.mark.parametrize("malformed", [False, True])
def test_toolchain_refuses_unverified_browser_archives(toolchain_installer, monkeypatch, tmp_path, malformed):
    browser = json.loads((ROOT / "requirements/ci-toolchain.lock.json").read_bytes())["browser"]
    downloads = []

    def download(url, timeout):
        downloads.append(url)
        return BytesIO(b"unexpected archive")

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setattr(toolchain_installer, "version", lambda name: browser["playwright_version"])
    monkeypatch.setattr(toolchain_installer, "urlopen", download)
    if malformed:
        browser["archives"][-1]["sha256"] = "a" * 62

    with pytest.raises(ValueError, match="Invalid SHA-256" if malformed else "archive does not match its lock"):
        toolchain_installer.install_browsers(browser)
    assert len(downloads) == (0 if malformed else 1)
    assert not list(tmp_path.iterdir())


def test_toolchain_digest_changes_with_each_build_input(tmp_path):
    workflow = yaml.load((ROOT / ".github/workflows/ci-toolchain.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    paths = [tmp_path / name for name in workflow["on"]["push"]["paths"]]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"original\n")

    script = (ROOT / ".github/scripts/ci_toolchain.sh").read_text(encoding="utf-8")
    inputs = ("recipe=", "locks=(", "build_files=(", "context_files=(", "lock_digest=")
    command = "\n".join(line for line in script.splitlines() if line.startswith(inputs))
    shell = ["bash", "-euo", "pipefail", "-c", command + '\nprintf "%s\\n" "$lock_digest"']
    baseline = subprocess.check_output(shell, cwd=tmp_path, text=True, timeout=5)
    for path in paths:
        path.write_bytes(b"changed\n")
        assert subprocess.check_output(shell, cwd=tmp_path, text=True, timeout=5) != baseline, path.name
        path.write_bytes(b"original\n")


@pytest.mark.parametrize(("scan_status", "tag_moved"), [(0, False), (1, False), (0, True)])
def test_toolchain_records_only_the_unchanged_scanned_image(tmp_path, scan_status, tag_moved):
    scanner = tmp_path / "trivy"
    scanner.write_text(f"""#!/bin/sh
printf '%s\\n' "$@" > "$SCAN_ARGS"
exit {scan_status}
""", encoding="utf-8")
    scanner.chmod(0o755)
    fixture = tmp_path / "fixture.tar.gz"
    with tarfile.open(fixture, "w:gz") as archive:
        archive.add(scanner, arcname="trivy")
    manifest = tmp_path / "lock.json"
    manifest.write_text(json.dumps({"scanner": {"url": "https://example.test/scanner.tar.gz",
                                                "sha256": sha256(fixture.read_bytes()).hexdigest()}}),
                        encoding="utf-8")
    context = tmp_path / "build"
    context.mkdir()
    output = tmp_path / "output"
    scan_args = tmp_path / "scan-args"
    script = (ROOT / ".github/scripts/ci_toolchain.sh").read_text(encoding="utf-8")
    stubs = JQ_STUB + '''
manifest=$1 context=$2 fixture=$3 GITHUB_OUTPUT=$4 lock_digest=test-lock
export SCAN_ARGS=$5
tag_moved=$6
curl() { cp "$fixture" "$context/scanner.tar.gz"; }
docker() {
    test "$*" = 'image inspect --format {{.Id}} ci-toolchain:verified'
    if [[ -f "$SCAN_ARGS" && "$tag_moved" == yes ]]; then
        printf 'sha256:%064d\\n' 1
    else
        printf 'sha256:%064d\\n' 0
    fi
}
'''
    command = stubs + script[script.index("scanner_url="):]
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", command, "scan", manifest, context, fixture, output, scan_args,
         "yes" if tag_moved else "no"],
        capture_output=True, text=True, timeout=5,
    )
    assert scan_args.read_text(encoding="utf-8").splitlines() == [
        "image", "--image-src", "docker", "--scanners", "vuln", "--severity", "HIGH,CRITICAL", "--ignore-unfixed",
        "--ignorefile", ".github/ci-toolchain-trivy-ignore.yaml", "--exit-code", "1", "--timeout", "3m",
        "ci-toolchain:verified",
    ]
    assert result.returncode == (1 if tag_moved else scan_status), result.stdout + result.stderr
    if result.returncode == 0:
        assert output.read_text(encoding="utf-8").splitlines() == ["lock_digest=test-lock", "image_id=sha256:" + "0" * 64]
    else:
        assert not output.exists()


@pytest.mark.parametrize("config_matches", [True, False])
def test_toolchain_publishes_only_the_scanned_image(tmp_path, config_matches):
    workflow = yaml.load((ROOT / ".github/workflows/ci-toolchain.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["publish"]["steps"]
    publish = next(step for step in steps if step.get("id") == "publish")
    assert publish["env"]["IMAGE_ID"] == "${{ steps.build.outputs.image_id }}"
    image_id = "sha256:" + "1" * 64
    digest = "sha256:" + "2" * 64
    output = tmp_path / "output"
    env = os.environ | {
        "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_SHA": "3" * 40, "GITHUB_REPOSITORY": "example/repo", "LOCK_DIGEST": "4" * 64,
        "IMAGE_ID": image_id, "PUSHED_DIGEST": digest, "CONFIG_DIGEST": image_id if config_matches else digest,
    }
    stubs = JQ_STUB + '''
docker() {
    case "$1" in
        tag) test "$2" = "$IMAGE_ID" && test "$3" = "$image:$tag" ;;
        push)
            test "$2" = "$image:$tag"
            printf '%s: digest: %s size: 1\\n' "$tag" "$PUSHED_DIGEST" ;;
        buildx)
            test "$*" = "buildx imagetools inspect --raw $image@$PUSHED_DIGEST"
            printf '{"config":{"digest":"%s"}}\\n' "$CONFIG_DIGEST" ;;
        *) return 1 ;;
    esac
}
'''
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", stubs + publish["run"]], env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == (0 if config_matches else 1), result.stdout + result.stderr
    if config_matches:
        assert output.read_text(encoding="utf-8").splitlines() == [
            "image=ghcr.io/example/repo-public", f"digest={digest}",
        ]
    else:
        assert not output.exists()


def checks_steps(job="checks"):
    jobs = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    return {step["name"]: step for step in jobs[job]["steps"] if "name" in step}


def test_chromium_download_is_off_the_static_and_unit_dependency_path():
    ci_text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    tests_text = (ROOT / ".github/workflows/ci-tests.yml").read_text(encoding="utf-8")
    for text in (ci_text, tests_text):
        assert "playwright install" not in text
        assert "install-deps" not in text
        assert "browser-bundle" not in text
    jobs = yaml.load(ci_text, Loader=yaml.BaseLoader)["jobs"]
    assert "browser-bundle" not in jobs
    for job in ("static", "unit", "pr-unit", "browser"):
        assert jobs[job]["needs"] == ["checks", "fast-static"]


def run_script(tmp_path, stand_ins, script, *, expected=0, shell=("bash", "-e", "-o", "pipefail")):
    path = tmp_path / "step.sh"
    path.write_text(stand_ins + "\n" + script, encoding="utf-8", newline="\n")
    run = subprocess.run([*shell, "./step.sh"], cwd=tmp_path,
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == expected, run.stdout + run.stderr
    return run.stdout.splitlines()


RETRY_CALL = 'bash -c "$CI_RETRY_INSTALL" retry_install'
TRANSIENT_PATTERN = re.compile(r"grep -Eiq \\\n\s*'([^']+)'")


def checks_retry_body(folder):
    """Expose the Checks job's retry body to a step harness, as GitHub does through the job environment."""
    jobs = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    (folder / "retry-install.sh").write_text(jobs["checks"]["env"]["CI_RETRY_INSTALL"], encoding="utf-8", newline="\n")
    return 'export CI_RETRY_INSTALL="$(cat retry-install.sh)"\n'


def test_checks_and_shard_retries_share_one_transient_error_pattern():
    jobs = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    shard = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_bytes(), Loader=yaml.BaseLoader)["jobs"]["tests"]
    fallback = next(step for step in shard["steps"] if step.get("name") == "Install hash-locked dependencies")
    patterns = [TRANSIENT_PATTERN.findall(text) for text in (jobs["checks"]["env"]["CI_RETRY_INSTALL"], fallback["run"])]
    assert len(patterns[0]) == len(patterns[1]) == 1 and patterns[0] == patterns[1]
    assert "server returned code (429|5[0-9][0-9])" in patterns[0][0] and "socket hang up" in patterns[0][0]
    retry_sites = {step["name"] for step in jobs["checks"]["steps"] if RETRY_CALL in step.get("run", "")}
    assert retry_sites == INSTALL_RETRY_SITES.keys()


@pytest.mark.parametrize(("pip_failures", "npm_failures", "transient", "expected_calls"), [
    (1, 1, True, ["pip", "pip", "npm", "npm"]),
    (3, 0, True, ["pip", "pip", "pip"]),
    (0, 3, True, ["pip", "npm", "npm", "npm"]),
    (3, 0, False, ["pip"]),
    (0, 3, False, ["pip", "npm"]),
])
def test_shard_fallback_retries_only_transient_download_errors(
        tmp_path, pip_failures, npm_failures, transient, expected_calls):
    job = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_bytes(),
                    Loader=yaml.BaseLoader)["jobs"]["tests"]
    steps = {step.get("name"): step for step in job["steps"]}
    fallback = steps["Install hash-locked dependencies"]
    assert fallback["if"] == steps["Install the committed runtime pins"]["if"] == (
        "inputs.suite == 'unit' && steps.core-bundle-cache.outputs.cache-hit != 'true'"
    )
    stubs = f"""
    export RUNNER_TEMP=$PWD CI_PYTHON_TEMP=$PWD GITHUB_WORKSPACE=$PWD GITHUB_PATH=$PWD/runtime-path
    export PIP_FAILURES={pip_failures} NPM_FAILURES={npm_failures} TRANSIENT={int(transient)}
    install_stub() {{
      local tool=$1 failures=$2 calls
      printf '%s\n' "$tool" >> "$RUNNER_TEMP/calls"
      calls=$(grep -c "^$tool$" "$RUNNER_TEMP/calls")
      if [ "$calls" -gt "$failures" ]; then return 0; fi
      if [ "$TRANSIENT" = 1 ]; then
        if [ "$tool" = pip ]; then
          echo 'ERROR: Could not install packages due to an OSError: Connection reset by peer' >&2
        else
          echo 'npm error code ECONNRESET' >&2
        fi
      elif [ "$tool" = pip ]; then
        echo 'ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE' >&2
      else
        echo 'npm error code EUSAGE' >&2
      fi
      return 19
    }}
    export -f install_stub
    python3() {{
      test "$1 $2" = '-m venv'
      mkdir -p "$3/bin"
      cat > "$3/bin/python" <<'PYTHON'
#!/bin/bash -e
[[ "$*" == '-m pip install '* && " $* " == *' --require-hashes '* && " $* " == *' --only-binary=:all: '* ]]
install_stub pip "$PIP_FAILURES"
PYTHON
      chmod +x "$3/bin/python"
    }}
    npm() {{
      [[ "$1 $2" == 'ci --ignore-scripts' ]]
      install_stub npm "$NPM_FAILURES"
    }}
    function sleep {{ printf '%s\n' "$1" >> "$RUNNER_TEMP/delays"; }}
    """
    recovered = pip_failures < 3 and npm_failures < 3
    output = run_script(tmp_path, stubs, fallback["run"], expected=0 if recovered else 19)
    assert (tmp_path / "calls").read_text().splitlines() == expected_calls
    if transient:
        assert (tmp_path / "delays").read_text().splitlines() == (["5", "5"] if recovered else ["5", "10"])
    else:
        assert not (tmp_path / "delays").exists()
    assert any(line.startswith("::error::") for line in output) == (not recovered)


@pytest.mark.parametrize(("line", "transient"), [
    ("ERROR: Could not install packages due to an OSError: Connection reset by peer", True),
    ("ERROR: HTTP error 503 while getting https://example.org/wheel.whl", True),
    ("ERROR: 429 Client Error: Too Many Requests for url: https://example.org/wheel.whl", True),
    ("npm error code ECONNRESET", True),
    ("npm error code E503", True),
    ("Error: Download failed: server returned code 503 body 'busy'. URL: https://example.org/browser.zip", True),
    ("Error: Request to https://example.org/browser.zip timed out after 30000ms", True),
    ("Error: socket hang up", True),
    ("Error: getaddrinfo EAI_AGAIN example.org", True),
    ("ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE", False),
    ("npm error code EINTEGRITY", False),
    ("npm error code EUSAGE", False),
    ("ERROR: 404 Client Error: Not Found for url: https://example.org/wheel.whl", False),
    ("Error: Download failed: server returned code 404 body 'missing'. URL: https://example.org/browser.zip", False),
    ("Error: Download failed: size mismatch, file size: 1, expected size: 2", False),
    ("warning: connection reset by peer, then a later usage failure", False),
], ids=lambda value: None if isinstance(value, bool) else re.sub(r"\W+", "-", value)[:48].strip("-"))
@pytest.mark.parametrize("failures", [1, 3])
def test_retry_install_retries_only_transient_download_errors(tmp_path, line, transient, failures):
    (tmp_path / "message").write_text(line + "\n", encoding="utf-8")
    stand_ins = checks_retry_body(tmp_path) + f"""
    export RUNNER_TEMP=$PWD
    fetch() {{
      printf '%s\\n' "$*" >> "$RUNNER_TEMP/calls"
      if [ "$(wc -l < "$RUNNER_TEMP/calls")" -gt {failures} ]; then echo fetched; return 0; fi
      cat "$RUNNER_TEMP/message" >&2
      return 23
    }}
    function sleep {{ printf '%s\\n' "$1" >> "$RUNNER_TEMP/delays"; }}
    export -f fetch sleep
    """
    recovered = transient and failures < 3
    output = run_script(tmp_path, stand_ins, f'{RETRY_CALL} "Download" fetch --locked "two words"',
                        expected=0 if recovered else 23, shell=("bash", "-e"))
    attempts = min(failures + 1, 3) if transient else 1
    assert (tmp_path / "calls").read_text().splitlines() == ["--locked two words"] * attempts
    delays = (tmp_path / "delays").read_text().splitlines() if (tmp_path / "delays").exists() else []
    assert delays == ["5", "10"][:attempts - 1]
    assert output.count("::warning::Download attempt 1 failed during download; retrying") == int(transient)
    assert ("fetched" in output) == recovered
    assert any(line == f"::error::Download failed after {attempts} attempt(s)" for line in output) == (not recovered)
    assert not list(tmp_path.glob("ci-install.*"))


INSTALL_RETRY_SITES = {
    "Install the trusted workflow parser": (
        "pip",
        "ERROR: Could not install packages due to an OSError: Connection reset by peer",
        "ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE",
    ),
    "Install hash-locked dependencies": ("npm", "npm error code ECONNRESET", "npm error code EINTEGRITY"),
}


@pytest.mark.parametrize("site", sorted(INSTALL_RETRY_SITES))
@pytest.mark.parametrize(("failures", "transient"), [(1, True), (3, True), (1, False)])
def test_checks_retries_only_transient_download_errors(tmp_path, site, failures, transient):
    tool, transient_line, permanent_line = INSTALL_RETRY_SITES[site]
    step = checks_steps()[site]
    assert RETRY_CALL in step["run"] and "shell" not in step
    (tmp_path / "message").write_text((transient_line if transient else permanent_line) + "\n", encoding="utf-8")
    stand_ins = checks_retry_body(tmp_path) + f"""
    export RUNNER_TEMP=$PWD GITHUB_WORKSPACE=$PWD GITHUB_PATH=$PWD/github-path GITHUB_ENV=$PWD/github-env
    fetch_stub() {{
      printf '%s\\n' "$1" >> "$RUNNER_TEMP/calls"
      if [ "$(grep -c "^$1$" "$RUNNER_TEMP/calls")" -gt {failures} ]; then return 0; fi
      cat "$RUNNER_TEMP/message" >&2
      return 19
    }}
    cat > policy-python <<'PYTHON'
#!/bin/bash -e
[[ "$*" == '-I -m pip install '* && " $* " == *' --require-hashes --only-binary=:all: '* ]]
[[ " $* " == *" --target $RUNNER_TEMP/policy-yaml -r requirements/policy.lock "* ]]
fetch_stub pip
PYTHON
    chmod +x policy-python
    python3() {{
      test "$1 $2" = '-m venv'
      mkdir -p "$3/bin"
      printf '#!/bin/bash -e\\n[[ " $* " == *" --require-hashes --only-binary=:all: "* ]]\\n' > "$3/bin/python"
      chmod +x "$3/bin/python"
    }}
    npm() {{
      [[ "$*" == 'ci --ignore-scripts --fetch-retries=3 --fetch-retry-mintimeout=5000 --fetch-retry-maxtimeout=20000' ]]
      fetch_stub npm
    }}
    function sleep {{ printf '%s\\n' "$1" >> "$RUNNER_TEMP/delays"; }}
    export -f fetch_stub npm sleep
    """
    script = step["run"].replace("${{ steps.policy-python.outputs.python }}", "$PWD/policy-python")
    recovered = transient and failures < 3
    # Checks steps have no explicit shell, so GitHub runs them under bash -e without pipefail.
    output = run_script(tmp_path, stand_ins, script, expected=0 if recovered else 19, shell=("bash", "-e"))
    attempts = min(failures + 1, 3) if transient else 1
    assert (tmp_path / "calls").read_text().splitlines() == [tool] * attempts
    delays = (tmp_path / "delays").read_text().splitlines() if (tmp_path / "delays").exists() else []
    assert delays == ["5", "10"][:attempts - 1]
    assert any(line.startswith("::error::") for line in output) == (not recovered)
    if site == "Install the trusted workflow parser":
        assert (tmp_path / "github-env").exists() == recovered


@pytest.mark.parametrize("matching_lock", [True, False])
def test_checks_reuses_only_python_already_verified_for_the_same_runtime_lock(tmp_path, matching_lock):
    candidate = tmp_path / "requirements"
    protected = tmp_path / ".trusted-controls" / "requirements"
    guard = tmp_path / "policy-guard" / "runtime-archives"
    for directory in (candidate, protected, guard):
        directory.mkdir(parents=True)
    (candidate / "ci-runtimes.json").write_text("candidate", encoding="utf-8")
    (protected / "ci-runtimes.json").write_text("candidate" if matching_lock else "other", encoding="utf-8")
    (guard / "python.tar").write_bytes(b"verified archive")
    stand_ins = """
    RUNNER_TEMP=$PWD
    GITHUB_WORKSPACE=$PWD
    GITHUB_PATH=$PWD/runtime-path
    POLICY_PYTHON=$PWD/python3
    python3() { printf '%s\n' "${@: -1}"; }
    """
    output = run_script(tmp_path, stand_ins, checks_steps()["Install the committed runtime pins"]["run"])
    archive = tmp_path / "runtime-archives" / "python.tar"
    assert output == (["node"] if matching_lock else ["python", "node"])
    assert archive.is_file() == matching_lock
    if matching_lock:
        assert archive.read_bytes() == b"verified archive"
        assert (tmp_path / "runtime-path").read_text().splitlines() == [str(tmp_path)]


def test_a_failed_parallel_web_build_fails_checks_even_when_browser_setup_succeeds(tmp_path):
    script = checks_steps()["Build web assets and compiled client modules"]["run"]
    stand_ins = """
    DEPENDENCY_SETUP=success
    python() {
      test "$*" = 'scripts/build_web.py' || return 2
      return 19
    }
    """
    run_script(tmp_path, stand_ins, script, expected=19)


def shard_timeout_minutes():
    limits = re.fullmatch(
        r"\$\{\{ inputs\.suite == 'unit' && \(\(github\.event_name == 'schedule' \|\| "
        r"github\.event_name == 'workflow_dispatch'\) && (\d+) \|\| (\d+)\) \|\| (\d+) \}\}",
        shard_job()["timeout-minutes"],
    )
    assert limits
    return tuple(map(int, limits.groups()))


def browser_toolchain_steps():
    job = shard_job()
    steps = job["steps"]
    pull = next(step for step in steps if step.get("id") == "browser-image")
    verify = next(step for step in steps if step.get("id") == "browser-toolchain")
    run_step = next(step for step in steps if step.get("name") == "Run the exact planned shard once")
    return job, steps, pull, verify, run_step


def test_browser_shards_use_pinned_toolchain_image_with_zero_online_fallback():
    job, steps, pull, verify, run_step = browser_toolchain_steps()
    assert "services" not in job
    pinned = job["env"]["CI_BROWSER_IMAGE"]
    assert re.fullmatch(r"ghcr\.io/shiftez-ai/shiftez-clinical-public@sha256:[0-9a-f]{64}", pinned)
    assert job["env"]["CI_BROWSER_PULL_SECONDS"] == "240"

    names = [step.get("name") for step in steps]
    postgres_idx = next(i for i, step in enumerate(steps) if step.get("id") == "postgres")
    checkout_idx = next(i for i, step in enumerate(steps) if step.get("uses", "").startswith("actions/checkout@"))
    assert names[0] == "Require GitHub-hosted execution"
    assert "if" not in steps[1]
    assert steps[2] == pull
    assert steps.index(pull) < checkout_idx < postgres_idx < steps.index(verify)
    assert pull["if"] == "inputs.suite == 'browser'"
    assert 'timeout --kill-after=2s "${CI_BROWSER_PULL_SECONDS}s" bash -eu -c "$CI_POSTGRES_SUPERVISOR"' in pull["run"]
    assert 'docker pull --quiet --platform linux/amd64 "$CI_BROWSER_IMAGE"' in pull["run"]
    assert ') < /dev/null > "$state/pull.log" 2>&1 &' in pull["run"]

    assert verify["if"] == "inputs.suite == 'browser'"
    assert names.index("Use the prebuilt core CI bundle") < steps.index(verify) < names.index("Build web inputs on the shard")

    toolchain_script = (ROOT / ".github/scripts/ci_toolchain.sh").read_text(encoding="utf-8")
    for prefix in ("recipe=", "build_files=(", "context_files=(", "locks=("):
        expected_line = next(line for line in toolchain_script.splitlines() if line.startswith(prefix))
        assert expected_line in verify["run"].splitlines(), prefix

    workflow_text = (ROOT / ".github/workflows/ci-tests.yml").read_text(encoding="utf-8")
    for retired in ("install-deps", "ci-browser.tar", "public-ci-apt", "PLAYWRIGHT_BROWSERS_PATH", "browser_bundle"):
        assert retired not in workflow_text
    assert "GH_TOKEN" not in run_step["run"] and "GITHUB_TOKEN" not in run_step["run"]


def populate_toolchain_lock_inputs(
    workspace: Path,
    *,
    policy_override: bytes = b"trusted-policy\n",
    candidate_overrides: dict[str, bytes] | None = None,
):
    workflow = yaml.load((ROOT / ".github/workflows/ci-toolchain.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    rels = workflow["on"]["push"]["paths"]
    overrides = candidate_overrides or {}
    for rel in rels:
        base_bytes = policy_override if rel == "requirements/policy.lock" else f"base:{rel}\n".encode()
        trusted_target = workspace / ".trusted-controls" / rel
        trusted_target.parent.mkdir(parents=True, exist_ok=True)
        trusted_target.write_bytes(base_bytes)

        cand_bytes = overrides.get(rel, f"candidate-policy-ignored:{rel}\n".encode() if rel == "requirements/policy.lock" else base_bytes)
        cand_target = workspace / "candidate" / rel
        cand_target.parent.mkdir(parents=True, exist_ok=True)
        cand_target.write_bytes(cand_bytes)

    script = (ROOT / ".github/scripts/ci_toolchain.sh").read_text(encoding="utf-8")
    recipe = next(line.split("=", 1)[1] for line in script.splitlines() if line.startswith("recipe="))
    build_files = next(line.removeprefix("build_files=(").removesuffix(")").split()
                       for line in script.splitlines() if line.startswith("build_files=("))
    context_files = next(line.removeprefix("context_files=(").removesuffix(")").split()
                         for line in script.splitlines() if line.startswith("context_files=("))
    locks = next(line.removeprefix("locks=(").removesuffix(")").split()
                 for line in script.splitlines() if line.startswith("locks=("))
    ordered = [recipe, *build_files, *context_files, *(f"requirements/{name}" for name in locks)]

    expected_outer = sha256()
    trusted_outer = sha256()
    for rel in ordered:
        trusted_src = workspace / ".trusted-controls" / rel
        cand_src = trusted_src if rel == "requirements/policy.lock" else (workspace / "candidate" / rel)
        expected_outer.update(f"{sha256(cand_src.read_bytes()).hexdigest()}  {rel}\n".encode())
        trusted_outer.update(f"{sha256(trusted_src.read_bytes()).hexdigest()}  {rel}\n".encode())
    return expected_outer.hexdigest(), trusted_outer.hexdigest()


def test_browser_toolchain_verify_accepts_matching_lock_and_prepares_runtime(tmp_path):
    job, _, _, verify, _ = browser_toolchain_steps()
    assert verify["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    expected_lock, trusted_lock = populate_toolchain_lock_inputs(tmp_path, policy_override=b"protected-policy-only\n")
    assert expected_lock == trusted_lock
    # Candidate's requirements/policy.lock intentionally differs from .trusted-controls/requirements/policy.lock.
    assert (tmp_path / "candidate/requirements/policy.lock").read_bytes() != (
        tmp_path / ".trusted-controls/requirements/policy.lock").read_bytes()

    runner_temp = tmp_path / "runner-temp"
    state = runner_temp / "ci-browser-image"
    state.mkdir(parents=True)
    (state / "pid").write_text("999999\n", encoding="utf-8")
    (state / "status").write_text("0\n", encoding="utf-8")
    pinned = job["env"]["CI_BROWSER_IMAGE"]
    stubs = tmp_path / "bin"
    stubs.mkdir()
    docker = stubs / "docker"
    docker.write_text(
        f"#!/bin/bash\nset -eu\n"
        f"test \"$1 $2\" = 'image inspect'\n"
        f"printf 'linux/amd64|{expected_lock}|{pinned} \\n'\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    gh_env = tmp_path / "github-env"
    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_ENV": str(gh_env),
        "EVENT_NAME": "schedule",
        "CI_BROWSER_IMAGE": pinned,
        "CI_BROWSER_PULL_SECONDS": "240",
    }
    result = subprocess.run(["bash", "-e", "-c", verify["run"]], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"::notice::browser toolchain verified ({pinned}, lock {expected_lock}," in result.stdout
    assert (runner_temp / "ci-browser-home/.cache").is_dir()
    assert (runner_temp / "ci-browser-home/.config").is_dir()
    assert (runner_temp / "ci-browser-tmp").is_dir()
    assert os.readlink(tmp_path / "candidate/node_modules") == "/opt/ci/node_modules"
    env_lines = dict(line.split("=", 1) for line in gh_env.read_text(encoding="utf-8").splitlines())
    assert env_lines["CI_BROWSER_RUN_IMAGE"] == pinned
    assert env_lines["CI_BROWSER_TOOLCHAIN_SOURCE"] == "prebuilt"
    assert env_lines["CI_BROWSER_LOCK_DIGEST"] == expected_lock
    assert env_lines["CI_BROWSER_PULL_WAIT_SECONDS"].isdigit()


@pytest.mark.parametrize("failure_mode", [
    "pull_failed",
    "pull_timeout",
    "inspect_missing",
    "wrong_platform",
    "digest_not_in_repodigests",
    "missing_lock_label",
    "mismatched_lock_label",
    "missing_lock_file",
    "symlinked_lock_file",
])
def test_browser_toolchain_verify_fails_closed_on_missing_or_mismatched_image(tmp_path, failure_mode):
    job, _, _, verify, _ = browser_toolchain_steps()
    expected_lock, _ = populate_toolchain_lock_inputs(tmp_path)
    pinned = job["env"]["CI_BROWSER_IMAGE"]
    runner_temp = tmp_path / "runner-temp"
    state = runner_temp / "ci-browser-image"
    state.mkdir(parents=True)
    (state / "pid").write_text("999999\n", encoding="utf-8")
    (state / "pull.log").write_text("synthetic pull log\n", encoding="utf-8")
    if failure_mode == "pull_failed":
        (state / "status").write_text("1\n", encoding="utf-8")
    elif failure_mode != "pull_timeout":
        (state / "status").write_text("0\n", encoding="utf-8")

    if failure_mode == "missing_lock_file":
        (tmp_path / "candidate/package-lock.json").unlink()
    elif failure_mode == "symlinked_lock_file":
        target = tmp_path / "candidate/package-lock.json"
        target.unlink()
        target.symlink_to(tmp_path / "candidate/package.json")

    stubs = tmp_path / "bin"
    stubs.mkdir()
    if failure_mode == "pull_timeout":
        timeout_stub = stubs / "timeout"
        timeout_stub.write_text("#!/bin/sh\nexit 124\n", encoding="utf-8")
        timeout_stub.chmod(0o755)

    platform = "linux/arm64" if failure_mode == "wrong_platform" else "linux/amd64"
    lock_label = "" if failure_mode == "missing_lock_label" else (
        "0" * 64 if failure_mode == "mismatched_lock_label" else expected_lock
    )
    digests = "ghcr.io/shiftez-ai/shiftez-clinical-public@sha256:" + "0" * 64 if failure_mode == "digest_not_in_repodigests" else pinned
    docker = stubs / "docker"
    if failure_mode == "inspect_missing":
        docker.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    else:
        docker.write_text(f"#!/bin/sh\nprintf '{platform}|{lock_label}|{digests} \\n'\n", encoding="utf-8")
    docker.chmod(0o755)

    gh_env = tmp_path / "github-env"
    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_ENV": str(gh_env),
        "EVENT_NAME": "schedule",
        "CI_BROWSER_IMAGE": pinned,
        "CI_BROWSER_PULL_SECONDS": "240",
    }
    result = subprocess.run(["bash", "-e", "-c", verify["run"]], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 1
    assert "::error::" in (result.stdout + result.stderr)
    assert not gh_env.exists()
    assert not (tmp_path / "candidate/node_modules").exists()
    assert "install-deps" not in (result.stdout + result.stderr)


@pytest.mark.parametrize("event_name", ["pull_request", "merge_group"])
def test_browser_toolchain_verify_builds_candidate_image_for_lock_input_pr(tmp_path, event_name):
    job, _, _, verify, _ = browser_toolchain_steps()
    pinned = job["env"]["CI_BROWSER_IMAGE"]
    stub_builder = (
        "#!/bin/bash\nset -eu\n"
        'test "$1" = browser\n'
        'test "$(cat requirements/policy.lock)" = "protected-policy-only"\n'
        'test "$(cat package-lock.json)" = "updated-package-lock"\n'
        'printf "built\\n" > "$RUNNER_TEMP/candidate-built.marker"\n'
    ).encode()
    expected_lock, trusted_lock = populate_toolchain_lock_inputs(
        tmp_path,
        policy_override=b"protected-policy-only\n",
        candidate_overrides={
            "package-lock.json": b"updated-package-lock\n",
            ".github/scripts/ci_toolchain.sh": stub_builder,
        },
    )
    assert expected_lock != trusted_lock

    runner_temp = tmp_path / "runner-temp"
    state = runner_temp / "ci-browser-image"
    state.mkdir(parents=True)
    (state / "pid").write_text("999999\n", encoding="utf-8")
    (state / "status").write_text("0\n", encoding="utf-8")

    stubs = tmp_path / "bin"
    stubs.mkdir()
    docker = stubs / "docker"
    docker.write_text(
        f"#!/bin/bash\nset -eu\n"
        f'test "$1 $2" = "image inspect"\n'
        f'target="${{@: -1}}"\n'
        f'if [ "$target" = "{pinned}" ]; then\n'
        f"  printf 'linux/amd64|{trusted_lock}|{pinned} \\n'\n"
        f'elif [ "$target" = "ci-toolchain:verified" ]; then\n'
        f"  printf 'linux/amd64|{expected_lock}\\n'\n"
        f'else\n  exit 1\nfi\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)

    gh_env = tmp_path / "github-env"
    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_ENV": str(gh_env),
        "EVENT_NAME": event_name,
        "CI_BROWSER_IMAGE": pinned,
        "CI_BROWSER_PULL_SECONDS": "240",
    }
    result = subprocess.run(["bash", "-e", "-c", verify["run"]], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (runner_temp / "candidate-built.marker").read_text(encoding="utf-8") == "built\n"
    assert (
        f"::notice::browser toolchain built from candidate lock inputs "
        f"(ci-toolchain:verified, lock {expected_lock}, base lock {trusted_lock})"
    ) in result.stdout
    env_lines = dict(line.split("=", 1) for line in gh_env.read_text(encoding="utf-8").splitlines())
    assert env_lines["CI_BROWSER_RUN_IMAGE"] == "ci-toolchain:verified"
    assert env_lines["CI_BROWSER_TOOLCHAIN_SOURCE"] == "candidate-build"
    assert env_lines["CI_BROWSER_LOCK_DIGEST"] == expected_lock
    assert os.readlink(tmp_path / "candidate/node_modules") == "/opt/ci/node_modules"


@pytest.mark.parametrize("case", [
    "stale_pinned_image_on_pr",
    "schedule_never_builds_candidate",
    "push_never_builds_candidate",
    "workflow_dispatch_never_builds_candidate",
    "candidate_build_fails",
    "candidate_build_wrong_lock",
    "candidate_build_wrong_platform",
])
def test_browser_toolchain_verify_candidate_build_still_fails_closed(tmp_path, case):
    job, _, _, verify, _ = browser_toolchain_steps()
    pinned = job["env"]["CI_BROWSER_IMAGE"]
    build_exit = 1 if case == "candidate_build_fails" else 0
    stub_builder = (
        f"#!/bin/bash\nprintf 'invoked\\n' > \"$RUNNER_TEMP/builder-invoked\"\nexit {build_exit}\n"
    ).encode()
    expected_lock, trusted_lock = populate_toolchain_lock_inputs(
        tmp_path,
        candidate_overrides={
            "package-lock.json": b"updated-package-lock\n",
            ".github/scripts/ci_toolchain.sh": stub_builder,
        },
    )
    assert expected_lock != trusted_lock

    event_name = {
        "schedule_never_builds_candidate": "schedule",
        "push_never_builds_candidate": "push",
        "workflow_dispatch_never_builds_candidate": "workflow_dispatch",
    }.get(case, "pull_request")
    pinned_lock = "0" * 64 if case == "stale_pinned_image_on_pr" else trusted_lock
    built_platform = "linux/arm64" if case == "candidate_build_wrong_platform" else "linux/amd64"
    built_lock = "f" * 64 if case == "candidate_build_wrong_lock" else expected_lock

    runner_temp = tmp_path / "runner-temp"
    state = runner_temp / "ci-browser-image"
    state.mkdir(parents=True)
    (state / "pid").write_text("999999\n", encoding="utf-8")
    (state / "status").write_text("0\n", encoding="utf-8")

    stubs = tmp_path / "bin"
    stubs.mkdir()
    docker = stubs / "docker"
    docker.write_text(
        f"#!/bin/bash\nset -eu\n"
        f'target="${{@: -1}}"\n'
        f'if [ "$target" = "{pinned}" ]; then\n'
        f"  printf 'linux/amd64|{pinned_lock}|{pinned} \\n'\n"
        f'elif [ "$target" = "ci-toolchain:verified" ]; then\n'
        f"  printf '{built_platform}|{built_lock}\\n'\n"
        f'else\n  exit 1\nfi\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)

    gh_env = tmp_path / "github-env"
    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_ENV": str(gh_env),
        "EVENT_NAME": event_name,
        "CI_BROWSER_IMAGE": pinned,
        "CI_BROWSER_PULL_SECONDS": "240",
    }
    result = subprocess.run(["bash", "-e", "-c", verify["run"]], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 1
    assert not gh_env.exists()
    assert not (tmp_path / "candidate/node_modules").exists()
    if case in {
        "stale_pinned_image_on_pr",
        "schedule_never_builds_candidate",
        "push_never_builds_candidate",
        "workflow_dispatch_never_builds_candidate",
    }:
        assert not (runner_temp / "builder-invoked").exists()
        assert "::error::Prebuilt browser toolchain lock mismatch" in (result.stdout + result.stderr)
    else:
        assert (runner_temp / "builder-invoked").exists()


def test_browser_shard_container_invocation_binds_workspace_user_and_env(tmp_path):
    job, _, _, _, run_step = browser_toolchain_steps()
    pinned = job["env"]["CI_BROWSER_IMAGE"]
    workspace = tmp_path / "workspace"
    (workspace / "candidate").mkdir(parents=True)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    outside_event = tmp_path / "outside-event.json"
    outside_event.write_text("{}\n", encoding="utf-8")

    stubs = tmp_path / "bin"
    stubs.mkdir()
    args_file = tmp_path / "docker-args.txt"
    docker = stubs / "docker"
    docker.write_text(f"#!/bin/bash\nprintf '%s\\n' \"$@\" > {args_file}\n", encoding="utf-8")
    docker.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "SUITE": "browser",
        "SHARD_INDEX": "3",
        "REPLICA": "1",
        "BASE_SHA": "a" * 40,
        "PLAN_SHA256": "b" * 64,
        "MEASUREMENT": "false",
        "GITHUB_WORKSPACE": str(workspace),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_EVENT_PATH": str(outside_event),
        "GITHUB_WORKFLOW_REF": "ShiftEZ-ai/shiftez-clinical/.github/workflows/ci.yml@refs/heads/main",
        "CI_BROWSER_IMAGE": pinned,
        "CI_BROWSER_RUN_IMAGE": pinned,
        "GH_TOKEN": "must-not-be-forwarded",
        "GITHUB_TOKEN": "must-not-be-forwarded",
    }
    result = subprocess.run(["bash", "-e", "-c", run_step["run"]], cwd=workspace / "candidate",
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    args = args_file.read_text(encoding="utf-8").splitlines()
    assert args[:6] == ["run", "--rm", "--init", "--network", "host", "--ipc=host"]
    assert args[args.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert f"{workspace}:{workspace}" in args
    assert f"{runner_temp}:{runner_temp}" in args
    assert f"{outside_event}:{outside_event}:ro" in args
    assert args[args.index("-w") + 1] == f"{workspace}/candidate"
    assert f"HOME={runner_temp}/ci-browser-home" in args
    assert f"XDG_CACHE_HOME={runner_temp}/ci-browser-home/.cache" in args
    assert f"XDG_CONFIG_HOME={runner_temp}/ci-browser-home/.config" in args
    assert f"TMPDIR={runner_temp}/ci-browser-tmp" in args
    assert "GITHUB_WORKFLOW_REF" in args
    assert "GH_TOKEN" not in args and "GITHUB_TOKEN" not in args
    assert not any(arg.startswith(("GH_TOKEN=", "GITHUB_TOKEN=", "PLAYWRIGHT_BROWSERS_PATH=")) for arg in args)
    image_idx = args.index(pinned)
    assert args[image_idx + 1:] == [
        "python", "-I", f"{workspace}/.trusted-controls/.github/scripts/trusted_ci.py", "run",
        "--suite", "browser", "--shard", "3", "--replica", "1",
        "--base-sha", "a" * 40, "--plan-sha256", "b" * 64, "--measurement", "false",
    ]


def test_the_shard_evidence_upload_is_retried_once():
    """Keep the original node ID while enforcing a single, mandatory publication."""
    job = shard_job()
    steps = job["steps"]
    upload, = [step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert "continue-on-error" not in job and "continue-on-error" not in upload
    assert upload["id"] == "evidence" and upload["if"] == "success()"
    run = steps[steps.index(upload) - 1]
    assert run["name"] == "Run the exact planned shard once" and "continue-on-error" not in run
    assert not any("steps.evidence.outcome" in step.get("if", "") for step in steps)
    config = upload["with"]
    assert "overwrite" not in config and config["if-no-files-found"] == "error"
    assert config["retention-days"] == "7" and config["include-hidden-files"] == "true"
    assert config["name"] == "ci-test-${{ github.run_attempt }}-${{ inputs.suite }}-${{ inputs.shard }}-${{ inputs.replica }}"
    paths = set(config["path"].splitlines())
    assert {"candidate/.run/reports/", "candidate/.run/traces/", "candidate/.run/api-logs/",
            "candidate/.run/failure-screenshots/"} <= paths
    assert "${{ inputs.suite == 'browser' && 'candidate/.run/captures/*.png' || '' }}" in paths


def shard_job():
    workflow = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    return workflow["jobs"]["tests"]


def test_unit_and_browser_shards_report_slow_tests():
    run = browser_toolchain_steps()[-1]["run"]
    browser, unit = run.split("\nelse\n")
    for branch in (browser, unit):
        assert 'trusted_ci.py" run' in branch
    runner = (ROOT / ".github/scripts/trusted_ci.py").read_text(encoding="utf-8")
    command = runner.split("def pytest_command(", 1)[1].split("def collection_ok(", 1)[0]
    assert '"--durations=10"' in command


def test_unit_shards_use_the_measured_timeout():
    jobs = json.loads((ROOT / ".github/ci-timings.json").read_bytes())["jobs"]
    events = jobs["unit"]["events"]
    full, pr, browser = shard_timeout_minutes()
    settings = json.loads((ROOT / "ci/bootstrap-settings.json").read_bytes())
    ceilings = {}
    for event, limit in (("schedule", full), ("workflow_dispatch", full), ("pull_request", pr)):
        if event != "pull_request":
            sampled = events[event].get("sampled_unit_shards", settings["unit_shards"])
            assert sampled >= settings["unit_shards"], event
            assert events[event]["shard_jobs"] == events[event]["runs"] * sampled, event
        maxima = sorted(events[event]["run_max_seconds"].values())
        assert maxima, event
        assert maxima[-1] < limit * 60, event
        p95 = maxima[math.ceil(len(maxima) * 0.95) - 1]
        ceilings[event] = max(3, math.ceil(p95 * 1.5 / 60))
    # Keep existing tighter Unit caps (20m full, 15m PR); measurements can only lower bounds here.
    assert pr == min(15, ceilings["pull_request"])
    assert full == min(20, max(ceilings["schedule"], ceilings["workflow_dispatch"]))
    browser_shards = settings["browser_shards"]
    browser_events = jobs["browser"]["events"]
    for event_name, event in browser_events.items():
        sampled = event.get("sampled_browser_shards", browser_shards)
        assert sampled >= browser_shards, event_name
        assert event["shard_jobs"] == event["runs"] * sampled, event_name
    browser_p95 = max(event["p95_seconds"] for event in browser_events.values())
    browser_max = max(event["max_seconds"] for event in browser_events.values())
    assert browser_max < browser * 60
    assert browser == max(3, math.ceil(browser_p95 * 1.5 / 60))


def run_with_timeout_status(script, status, tmp_path, monkeypatch):
    timeout = tmp_path / "timeout"
    timeout.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@"\nexit {status}\n', encoding="utf-8")
    timeout.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    return subprocess.run(["bash", "-eo", "pipefail", "-c", script],
                          capture_output=True, text=True, timeout=5)


def shard_postgres_steps():
    steps = shard_job()["steps"]
    start = next(step for step in steps if step.get("id") == "postgres")
    wait = next(step for step in steps if step.get("name") == "Wait for the disposable shard database")
    check = next(step for step in steps if step.get("name") == "Check Postgres and retain runner/setup evidence")
    return steps, start, wait, check


def test_shard_postgres_startup_refuses_a_timeout(tmp_path, monkeypatch):
    steps, start, wait, check = shard_postgres_steps()
    # Only the readiness wait sits on the path to the tests; the setup steps between them overlap start-up.
    assert steps.index(start) + 1 < steps.index(wait) == steps.index(check) - 1
    assert wait["if"] == "steps.postgres.outcome == 'success'"
    assert "--publish 127.0.0.1::5432/tcp" in start["run"] and '"$CI_POSTGRES_IMAGE"' in start["run"]
    job_env = shard_job()["env"]
    assert job_env["CI_POSTGRES_STARTUP_SECONDS"] == "90"
    assert 'timeout --kill-after=2s "${CI_POSTGRES_STARTUP_SECONDS}s" bash -eu' in start["run"]
    assert "pg_isready -q -h 127.0.0.1" in start["run"]
    assert "TEST_POSTGRES_URL=" in start["run"] and "CI_POSTGRES_CONTAINER=" in start["run"]

    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    for key in ("CI_POSTGRES_JOIN", "CI_POSTGRES_STARTUP_SECONDS"):
        monkeypatch.setenv(key, job_env[key])
    state = tmp_path / "ci-postgres"
    state.mkdir()
    (state / "start.log").touch()
    result = run_with_timeout_status(wait["run"], 124, tmp_path, monkeypatch)
    assert result.returncode == 1, result.stderr
    assert "::error::Disposable shard PostgreSQL failed to become ready" in result.stdout


@pytest.mark.parametrize("step_id, marker", [("browser-image", "PULL"), ("postgres", "POSTGRES")])
@pytest.mark.parametrize("failures", [0, 1, 2, 3])
def test_pinned_image_pull_stops_on_success_or_third_failure(step_id, marker, failures):
    job = shard_job()
    script = next(step["run"] for step in job["steps"] if step.get("id") == step_id)
    body = script.split(f"3<<'{marker}'", 1)[1].split("\n", 1)[1].split(f"\n{marker}\n", 1)[0]
    if step_id == "postgres":
        assert '3<<< "$CI_POSTGRES_PULL"' in job["steps"][1]["run"]
        body = job["env"]["CI_POSTGRES_PULL"]
    # Stop before container creation and record backoff without waiting.
    stubs = """
    exec 4>&2
    pulls=0
    docker() {
      case "$1" in
        image) return 1 ;;
        login) return 0 ;;
        pull) echo pull >&4; pulls=$((pulls + 1)); [ "$pulls" -gt "$FAILURES" ] ;;
        *) exit 2 ;;
      esac
    }
    function sleep { echo "sleep $1" >&2; }
    touch() { exit 0; }
    """
    result = subprocess.run(["bash", "-eu", "-c", stubs + body, "test", "state"],
                            env={**os.environ, **job["env"], "FAILURES": str(failures),
                                 "GHCR_TOKEN": "synthetic", "GITHUB_ACTOR": "tester"}, capture_output=True, text=True)
    assert result.returncode == int(failures == 3)
    expected = ["pull", "sleep 2", "pull", "sleep 4", "pull"][:2 * failures + 1]
    if step_id == "postgres" and failures == 3:
        expected.append("Postgres image pull failed")
    assert result.stderr.splitlines() == expected


def test_shard_pulls_the_database_image_early_without_blocking():
    job = shard_job()
    steps, start, _, _ = shard_postgres_steps()
    prefetch = steps[1]
    assert steps[0]["name"] == "Require GitHub-hosted execution"
    assert "if" not in prefetch
    assert prefetch["env"] == {"GHCR_TOKEN": "${{ github.token }}"}
    assert "GHCR_TOKEN" not in job["env"]
    assert not any("GHCR_TOKEN" in step.get("env", {}) for step in steps[2:])
    guard = next(step for step in steps if step.get("id") == "postgres-auth-clean")
    assert guard["if"] == f"always() && steps.{prefetch['id']}.outcome == 'success'"
    assert steps.index(prefetch) < steps.index(guard) < next(
        i for i, step in enumerate(steps) if step.get("name") == "Load initial controls from the exact PR head"
    )
    assert steps.index(prefetch) < next(i for i, step in enumerate(steps) if "checkout@" in step.get("uses", ""))
    assert '3<<< "$CI_POSTGRES_PULL"' in prefetch["run"] and "docker run" not in prefetch["run"]
    assert 'docker pull --quiet --platform linux/amd64 "$CI_POSTGRES_IMAGE"' in job["env"]["CI_POSTGRES_PULL"]
    assert ') < /dev/null > "$state/pull.log" 2>&1 &' in prefetch["run"]
    assert start["if"] == "inputs.suite == 'browser' || steps.shard-features.outputs.needs_postgres == 'true'"
    script = start["run"]
    assert script.index('timeout --kill-after=2s') < script.index('cat "$image/status"') < script.index("docker run")
    assert ') < /dev/null > "$state/start.log" 2>&1 &' in script
    image = job["env"]["CI_POSTGRES_IMAGE"]
    assert re.fullmatch(r"ghcr\.io/shiftez-ai/shiftez-clinical-public@sha256:[0-9a-f]{64}", image)
    workflow_text = (ROOT / ".github/workflows/ci-tests.yml").read_text(encoding="utf-8")
    assert "public.ecr.aws" not in workflow_text and "secrets." not in workflow_text
    assert workflow_text.count('docker pull --quiet --platform linux/amd64 "$CI_POSTGRES_IMAGE"') == 1
    assert "--pull=never" in script and "docker pull" not in script
    assert not re.search(r"(?<![/\w.-])postgres@sha256:", workflow_text)


def shard_postgres_harness(tmp_path, docker_script, *, prefetched=True):
    if prefetched:
        (tmp_path / "ci-postgres-image").mkdir()
        (tmp_path / "ci-postgres-image/status").write_text("0\n")
        (tmp_path / "ci-postgres-image/wait").write_text("0\n")
    _, start, wait, _ = shard_postgres_steps()
    job_env = shard_job()["env"]
    stubs = tmp_path / "bin"
    stubs.mkdir()
    docker = stubs / "docker"
    docker.write_text("#!/bin/bash\nset -eu\n" + docker_script, encoding="utf-8")
    docker.chmod(0o755)
    settings = {key: value for key, value in job_env.items() if key.startswith("CI_POSTGRES_")}
    env = {**os.environ, **settings, **start["env"], "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
           "RUNNER_TEMP": str(tmp_path), "GITHUB_ENV": str(tmp_path / "env")}
    return start["run"], wait["run"], env


@pytest.mark.parametrize("run_status", [0, 1])
def test_shard_postgres_starts_in_the_background_and_is_ready_before_the_tests(tmp_path, run_status):
    release = tmp_path / "release-start"
    os.mkfifo(release)
    start, wait, env = shard_postgres_harness(tmp_path, f"""
case "$1" in
  image) exit 0 ;;
  run) printf '%s\\n' "$@" > "$RUNNER_TEMP/run-args"
       read -r release < "$RUNNER_TEMP/release-start"
       [ {run_status} = 0 ] || {{ echo 'synthetic pull failure' >&2; exit 1; }}; echo synthetic-container ;;
  port) test "$2 $3" = 'synthetic-container 5432/tcp' && echo 127.0.0.1:54321 ;;
  exec) test -f "$RUNNER_TEMP/probed" && exit 0; touch "$RUNNER_TEMP/probed"; exit 1 ;;
  *) exit 2 ;;
esac
""")
    with os.fdopen(os.open(release, os.O_RDWR), "w") as signal:
        subprocess.run(["bash", "-e", "-c", start], env=env, check=True, timeout=10)
        assert not (tmp_path / "ci-postgres/status").exists()
        signal.write("start\n")
        signal.flush()
        result = subprocess.run(["bash", "-e", "-c", wait], env=env, capture_output=True, text=True, timeout=30)
    args = (tmp_path / "run-args").read_text().splitlines()
    expected_pg_flags = [
        "-c", "fsync=off",
        "-c", "synchronous_commit=off",
        "-c", "full_page_writes=off",
        "-c", "random_page_cost=1.1",
        "-c", "checkpoint_timeout=1h",
        "-c", "max_wal_size=1GB",
    ]
    image_index = args.index(env["CI_POSTGRES_IMAGE"])
    assert args[:4] == ["run", "--detach", "--name", env["CI_POSTGRES_NAME"]]
    assert args[image_index + 1:] == expected_pg_flags
    assert args[args.index("--tmpfs") + 1] == "/var/lib/postgresql/data:rw,noexec,nosuid"
    assert args[args.index("POSTGRES_INITDB_ARGS=--no-sync") - 1] == "--env"
    assert "--pull=never" in args
    assert args[args.index("--label") + 1] == env["CI_POSTGRES_LABEL"]
    assert "127.0.0.1::5432/tcp" in args
    if run_status:
        assert result.returncode == 1
        assert "synthetic pull failure" in result.stdout
        assert "::error::Disposable shard PostgreSQL failed to become ready" in result.stdout
        assert not (tmp_path / "env").exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert re.search(r"Postgres image wait=\d+s, container to ready=\d+s", result.stdout)
        credentials = f"{env['POSTGRES_USER']}:{env['POSTGRES_PASSWORD']}"
        assert (tmp_path / "env").read_text().splitlines() == [
            "CI_POSTGRES_CONTAINER=synthetic-container",
            f"TEST_POSTGRES_URL=postgresql+psycopg://{credentials}@127.0.0.1:54321/{env['POSTGRES_DB']}",
        ]


def test_shard_postgres_records_fsync_in_both_setup_probes():
    _, _, _, check = shard_postgres_steps()
    probes = check["run"].split("\nPY\n")
    assert len(probes) >= 3
    for probe in probes[:2]:
        assert "SHOW fsync" in probe
        assert "evidence['postgres_fsync']" in probe


@pytest.mark.parametrize("failure, expected_status", [("bundle", "0"), ("readiness", "137")])
def test_shard_postgres_cleanup_waits_for_startup_to_settle(tmp_path, failure, expected_status):
    steps = {step.get("name"): step for step in shard_job()["steps"]}
    release = tmp_path / "release-create"
    os.mkfifo(release)
    os.mkfifo(tmp_path / "create-started")
    start, wait, env = shard_postgres_harness(tmp_path, """
case "$1" in
  run) if [ "$FAILURE" = bundle ]; then
         printf 'creating\\n' > "$RUNNER_TEMP/create-started"
         read -r release < "$RUNNER_TEMP/release-create"
       fi
       touch "$RUNNER_TEMP/container"; echo synthetic-container ;;
  port) echo 127.0.0.1:54321 ;;
  exec) if [ "$FAILURE" = readiness ]; then
          kill -ALRM "$(cat "$RUNNER_TEMP/startup-timer")"
          read -r never < "$RUNNER_TEMP/release-create"
        fi ;;
  container) test -f "$RUNNER_TEMP/container" && echo synthetic-container ;;
  rm) cat "$RUNNER_TEMP/ci-postgres/status" > "$RUNNER_TEMP/status-at-removal"
      printf '%s\\n' "$@" > "$RUNNER_TEMP/remove-args"
      rm "$RUNNER_TEMP/container" ;;
  *) exit 2 ;;
esac
""")
    # Trigger the real startup timer from pg_isready. For a pending create, let the join step release it.
    env.update(FAILURE=failure, REAL_TIMEOUT=shutil.which("timeout"))
    timeout = tmp_path / "bin/timeout"
    timeout.write_text("""#!/bin/bash
set -eu
if [ "$2" = "${CI_POSTGRES_STARTUP_SECONDS}s" ]; then
  echo "$$" > "$RUNNER_TEMP/startup-timer"
elif [ "$3" = bash ] && [ "$FAILURE" = bundle ]; then
  printf 'start\\n' > "$RUNNER_TEMP/release-create"
fi
exec "$REAL_TIMEOUT" "$@"
""", encoding="utf-8")
    timeout.chmod(0o755)
    with os.fdopen(os.open(release, os.O_RDWR), "r"):
        subprocess.run(["bash", "-e", "-c", start], env=env, check=True, timeout=5)
        if failure == "bundle":
            subprocess.run(["bash", "-c", 'read -r started < "$RUNNER_TEMP/create-started"'], env=env,
                           check=True, timeout=5)
            (tmp_path / "ci-core-bundle.status").write_text("1\n", encoding="utf-8")
            (tmp_path / "ci-core-bundle.log").write_text("synthetic corrupt bundle\n", encoding="utf-8")
            failed_step = steps["Use the prebuilt core CI bundle"]["run"]
        else:
            failed_step = wait
        result = subprocess.run(["bash", "-e", "-c", failed_step], env=env, capture_output=True, text=True, timeout=5)
        assert result.returncode == 1, result.stdout + result.stderr
        assert not (tmp_path / "env").exists()
        assert (tmp_path / "ci-postgres/status").exists() == (failure == "readiness")
        cleanup = steps["Remove the disposable shard database"]["run"]
        result = subprocess.run(["bash", "-e", "-c", cleanup], env=env, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0 and result.stdout == "", result.stdout + result.stderr
    assert (tmp_path / "status-at-removal").read_text() == f"{expected_status}\n"
    assert (tmp_path / "remove-args").read_text().splitlines() == ["rm", "--force", "--volumes", "synthetic-container"]
    assert not (tmp_path / "container").exists()


def run_shard_postgres_late_creation(tmp_path, register_at_lookup):
    release = tmp_path / "blocked-client"
    os.mkfifo(release)
    start, wait, env = shard_postgres_harness(tmp_path, """
case "$1" in
  image) exit 0 ;;
  run) printf '%s\\n' "$@" > "$RUNNER_TEMP/pending-create"
       kill -ALRM "$(cat "$RUNNER_TEMP/startup-timer")"
       read -r never < "$RUNNER_TEMP/blocked-client" ;;
  container)
    printf '%s\\n' "$@" > "$RUNNER_TEMP/list-args"
    lookup=$(cat "$RUNNER_TEMP/lookup-count")
    lookup=$((lookup + 1))
    printf '%s\\n' "$lookup" > "$RUNNER_TEMP/lookup-count"
    if [ "$lookup" = "$REGISTER_AT_LOOKUP" ] && [ -f "$RUNNER_TEMP/pending-create" ]; then
      [ "$(cat "$RUNNER_TEMP/ci-postgres/status")" = 137 ]
      # This lookup saw no container. The engine completes the pending create afterwards.
      mv "$RUNNER_TEMP/pending-create" "$RUNNER_TEMP/late-container"
    elif [ -f "$RUNNER_TEMP/late-container" ]; then
      echo synthetic-container
    fi ;;
  rm) printf '%s\\n' "$@" > "$RUNNER_TEMP/remove-args"
      rm "$RUNNER_TEMP/late-container" 2>/dev/null ;;
  *) exit 2 ;;
esac
""")
    (tmp_path / "lookup-count").write_text("0\n", encoding="utf-8")
    env["REGISTER_AT_LOOKUP"] = str(register_at_lookup)
    env["REAL_TIMEOUT"] = shutil.which("timeout")
    timeout = tmp_path / "bin/timeout"
    timeout.write_text("""#!/bin/bash
if [ "$2" = "${CI_POSTGRES_STARTUP_SECONDS}s" ]; then
  echo "$$" > "$RUNNER_TEMP/startup-timer"
fi
exec "$REAL_TIMEOUT" "$@"
""", encoding="utf-8")
    timeout.chmod(0o755)
    # The stand-in advances on lookups, so cleanup's retry delay need not elapse in this test.
    sleep = tmp_path / "bin/sleep"
    env["REAL_SLEEP"] = shutil.which("sleep")
    sleep.write_text('#!/bin/sh\n[ "$1" = 2 ] || exec "$REAL_SLEEP" "$@"\n', encoding="utf-8")
    sleep.chmod(0o755)
    with os.fdopen(os.open(release, os.O_RDWR), "r"):
        subprocess.run(["bash", "-e", "-c", start], env=env, check=True, timeout=5)
        result = subprocess.run(["bash", "-e", "-c", wait], env=env, capture_output=True, text=True, timeout=5)
        assert result.returncode == 1, result.stdout + result.stderr
        assert not (tmp_path / "env").exists()
        cleanup = shard_job()["steps"][-1]["run"]
        result = subprocess.run(["bash", "-e", "-c", cleanup], env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    args = (tmp_path / "list-args").read_text().splitlines()
    assert f"name=^/{env['CI_POSTGRES_NAME']}$" in args and f"label={env['CI_POSTGRES_LABEL']}" in args
    return result.stdout


def test_shard_postgres_cleanup_removes_a_container_registered_after_the_client_times_out(tmp_path):
    assert run_shard_postgres_late_creation(tmp_path, register_at_lookup=1) == ""
    assert not (tmp_path / "late-container").exists(), "the engine registered a container after the first cleanup lookup"
    assert (tmp_path / "remove-args").read_text().splitlines() == ["rm", "--force", "--volumes", "synthetic-container"]


def test_shard_postgres_cleanup_warns_when_creation_outlasts_the_final_lookup(tmp_path):
    output = run_shard_postgres_late_creation(tmp_path, register_at_lookup=5)
    assert (tmp_path / "lookup-count").read_text().strip() == "5"
    assert (tmp_path / "late-container").exists() and not (tmp_path / "remove-args").exists()
    assert "::warning::Disposable shard PostgreSQL cleanup remains unresolved" in output


@pytest.mark.parametrize("corrupt", [False, True])
def test_the_core_bundle_unpacks_in_the_background_and_is_checked_before_first_use(tmp_path, corrupt):
    steps = shard_job()["steps"]
    names = [step.get("name") for step in steps]
    restore = steps[names.index("Restore the prebuilt core CI bundle")]
    unpack = steps[names.index("Unpack the prebuilt core CI bundle in the background")]
    use = steps[names.index("Use the prebuilt core CI bundle")]
    hit = "inputs.suite == 'unit' && steps.core-bundle-cache.outputs.cache-hit == 'true'"
    assert restore["id"] == "core-bundle-cache" and restore["if"] == "inputs.suite == 'unit' && inputs.bootstrap != 'true'"
    assert unpack["if"] == use["if"] == hit
    # Steps between the unpack and its use keep the runner's own Python: the bundle joins PATH only once it is whole.
    assert "GITHUB_PATH" not in unpack["run"] and "GITHUB_ENV" not in unpack["run"]
    assert (names.index("Detect shard feature requirements")
            < names.index("Bind the census revision to the triggering event")
            < names.index("Add the census revision from the protected clone")
            < names.index(restore["name"]) < names.index(unpack["name"]) < names.index("Download PR web inputs")
            < names.index("Verify the census worktree") < names.index("Install the committed runtime pins")
            < names.index(use["name"]) < names.index("Verify and extract PR web inputs"))
    assert names.index("Install hash-locked dependencies") < names.index(use["name"])
    assert names.index(use["name"]) < names.index("Build web inputs on the shard")

    runner = tmp_path / "runner"
    runner.mkdir()
    bundle = tmp_path / "bundle-source/shiftez-ci-core"
    for tool in ("public-ci-venv/bin/python3", "node/bin/node"):
        (bundle / tool).parent.mkdir(parents=True)
        (bundle / tool).write_text("#!/bin/sh\n", encoding="utf-8")
        (bundle / tool).chmod(0o755)
    (bundle / "node_modules").mkdir()
    # Hosted runners ship zstd (actions/runner-images Ubuntu 24.04 readme); test containers may not. GNU tar runs
    # the zstd program from PATH, so a stand-in keeps this test about the workflow logic: it passes a valid bundle
    # through and refuses a corrupt one the way zstd does.
    assert 'tar --zstd -xf "$RUNNER_TEMP/ci-core-bundle.tar.zst" -C /tmp' in unpack["run"]
    stubs = tmp_path / "bin"
    stubs.mkdir()
    refusal = "echo 'zstd: /*stdin*\\: unsupported format' >&2; exit 1"
    (stubs / "zstd").write_text(f"#!/bin/sh\n{refusal if corrupt else 'exec cat'}\n", encoding="utf-8")
    (stubs / "zstd").chmod(0o755)
    archive = runner / "ci-core-bundle.tar.zst"
    if corrupt:
        archive.write_bytes(b"not a bundle")
    else:
        with tarfile.open(archive, "w") as bundle_tar:
            bundle_tar.add(bundle, arcname=bundle.name)
    # The workflow unpacks under /tmp; this harness uses its own folder.
    root = tmp_path / "unpacked"
    root.mkdir()
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    env = {**os.environ, "RUNNER_TEMP": str(runner), "GITHUB_PATH": str(tmp_path / "path"),
           "GITHUB_ENV": str(tmp_path / "env"), "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"}
    for step, cwd in ((unpack, tmp_path), (use, candidate)):
        script = step["run"].replace("-C /tmp", f"-C {root}").replace("bundle=/tmp/", f"bundle={root}/")
        result = subprocess.run(["bash", "-e", "-c", script], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    unpacked = root / "shiftez-ci-core"
    if corrupt:
        assert result.returncode == 1
        assert "unsupported format" in result.stdout
        assert not (tmp_path / "path").exists() and not (candidate / "node_modules").exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "path").read_text().splitlines() == [f"{unpacked}/public-ci-venv/bin", f"{unpacked}/node/bin"]
        assert (tmp_path / "env").read_text().splitlines() == [f"CI_PYTHON_TEMP={unpacked}"]
        assert (candidate / "node_modules").resolve() == (unpacked / "node_modules").resolve()


@pytest.mark.parametrize("cleanup_status", [0, 124])
def test_shard_postgres_cleanup_is_bounded_and_preserves_the_result(tmp_path, monkeypatch, cleanup_status):
    job = shard_job()
    assert "services" not in job
    steps = job["steps"]
    cleanup = steps[-1]
    assert cleanup["name"] == "Remove the disposable shard database"
    assert cleanup["if"] == "always() && steps.postgres.outcome != '' && steps.postgres.outcome != 'skipped'"
    assert steps[-2]["name"] == "Retain first-attempt reports and failure evidence"

    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("CI_POSTGRES_NAME", job["env"]["CI_POSTGRES_NAME"])
    monkeypatch.setenv("CI_POSTGRES_SUPERVISOR", job["env"]["CI_POSTGRES_SUPERVISOR"])
    result = run_with_timeout_status(cleanup["run"], cleanup_status, tmp_path, monkeypatch)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[:5] == ["--kill-after=2s", "15s", "bash", "-eu", "-c"]
    assert ("::warning::" in result.stdout) == (cleanup_status != 0)


def stalled_postgres_client(tmp_path, operation, timer):
    start, wait, env = shard_postgres_harness(tmp_path, """
if [ "$1" = "$STALL_OPERATION" ]; then
  exec "$TEST_PYTHON" -I "$RUNNER_TEMP/stalled-client.py"
fi
case "$1" in
  image) exit 1 ;;
  login) exit 0 ;;
  run|container) echo synthetic-container ;;
  port) echo 127.0.0.1:54321 ;;
  *) exit 2 ;;
esac
""", prefetched=operation not in {"pull", "login"})
    env.update(STALL_OPERATION=operation, TEST_PYTHON=sys.executable, REAL_TIMEOUT=shutil.which("timeout"),
               STALL_TIMER=timer)
    timeout = tmp_path / "bin/timeout"
    timeout.write_text("""#!/bin/bash
if [ "$1" = --kill-after=2s ] && [ "$2" = "$STALL_TIMER" ]; then
  echo "$$" > "$RUNNER_TEMP/client-timer"
fi
exec "$REAL_TIMEOUT" "$@"
""", encoding="utf-8")
    timeout.chmod(0o755)
    (tmp_path / "stalled-client.py").write_text("""import os
from pathlib import Path
import signal

root = Path(os.environ["RUNNER_TEMP"])
signal.signal(signal.SIGTERM, signal.SIG_IGN)
(root / "client-pid").write_text(str(os.getpid()))
os.kill(int((root / "client-timer").read_text()), signal.SIGALRM)
while True:
    signal.pause()
""", encoding="utf-8")
    return start, wait, env


def process_exited(target_pid: int) -> bool:
    if hasattr(os, "pidfd_open"):
        try:
            fd = os.pidfd_open(target_pid)
        except ProcessLookupError:
            return True
        try:
            return bool(select.select([fd], [], [], 0)[0])
        finally:
            os.close(fd)
    if Path("/proc").is_dir():
        try:
            stat = Path(f"/proc/{target_pid}/stat").read_text(encoding="utf-8")
        except (FileNotFoundError, ProcessLookupError):
            return True
        state = stat.rsplit(") ", 1)[1].split(" ", 1)[0]
        return state in {"Z", "X", "x"}
    try:
        os.kill(target_pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_process_exited_falls_back_when_pidfd_open_is_absent(monkeypatch):
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    with subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"]) as proc:
        try:
            assert not process_exited(proc.pid)
        finally:
            proc.kill()
            proc.wait(timeout=5)
    assert process_exited(proc.pid)


@pytest.mark.parametrize("operation", ["login", "pull", "run", "exec"])
def test_shard_postgres_startup_kills_a_stalled_client(tmp_path, operation):
    timer = shard_job()["env"]["CI_POSTGRES_STARTUP_SECONDS"] + "s"
    start, wait, env = stalled_postgres_client(tmp_path, operation, timer)
    pid = tmp_path / "client-pid"
    try:
        if operation in {"login", "pull"}:
            run_postgres_prefetch(tmp_path, env)
            assert (tmp_path / "ci-postgres-image/status").read_text().strip() == "137"
        subprocess.run(["bash", "-e", "-c", start], env=env, check=True, timeout=5)
        result = subprocess.run(["bash", "-e", "-c", wait], env=env, capture_output=True, text=True, timeout=5)
        assert result.returncode == 1 and "failed to become ready" in result.stdout
        assert (tmp_path / "ci-postgres/status").read_text().strip() != "0"
        # Startup redirects both streams. pidfd_open or /proc/<pid>/stat also detects exit before reaping an orphan.
        assert process_exited(int(pid.read_text())), f"{operation} client survived the startup deadline"
    except BaseException:
        if pid.exists():
            with suppress(ProcessLookupError):
                os.kill(int(pid.read_text()), signal.SIGKILL)
        raise


@pytest.mark.parametrize("operation", ["container", "rm"])
def test_shard_postgres_cleanup_kills_a_stalled_client(tmp_path, operation):
    _, _, env = stalled_postgres_client(tmp_path, operation, "15s")
    cleanup = shard_job()["steps"][-1]["run"]
    with subprocess.Popen(["bash", "-e", "-c", cleanup], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pid = tmp_path / "client-pid"
            if pid.is_file():
                with suppress(ProcessLookupError):
                    os.kill(int(pid.read_text()), signal.SIGKILL)
            process.kill()
            process.communicate()
            raise AssertionError("Cleanup left the stalled client holding its output streams") from None
    assert (tmp_path / "client-pid").is_file(), stderr
    assert process.returncode == 0, stderr
    assert "::warning::Disposable shard PostgreSQL cleanup remains unresolved" in stdout


def pipeline_replay_step():
    jobs = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    return next(step for step in jobs["static"]["steps"] if step.get("name") == "Pipeline tests under the merge-group event")


def test_pull_request_checks_run_the_pipeline_tests_as_a_merge_group():
    step = pipeline_replay_step()
    assert step["if"] == "github.event_name == 'pull_request'"
    assert "GITHUB_EVENT_NAME=merge_group python" in step["run"]
    assert '"-m", "pytest"' in step["run"]
    assert '"--durations=10"' in step["run"]
    assert step["env"]["AFFECTED_UNIT_FILES"] == "${{ needs.checks.outputs.affected_unit_files }}"
    assert 'if affected else glob.glob("tests/test_*.py")' in step["run"]
    pattern = step["run"].split('re.compile(rb"', 1)[1].split('"', 1)[0]
    for module in ("make_known_failures", "trusted_ci", "trusted_verdict", "canary_evidence", "latest_reports", "node_census",
                   "hosted_ci", "working_policy", "review_verdict", "ci_artifacts"):
        assert module in pattern.split("|")


def test_merge_group_replay_selects_references_outside_comments(monkeypatch, tmp_path):
    script = pipeline_replay_step()["run"].split("\n", 1)[1].rsplit("\nPY", 1)[0]
    monkeypatch.chdir(tmp_path)
    Path("tests").mkdir()
    sources = {
        "tests/test_notes.py": "# Covered in tests/test_review_verdict.py\nx = 1  # hosted_ci",
        "tests/test_import.py": "# trusted_ci\nfrom trusted_ci import plan",
        "tests/test_path.py": 'path = "#/.github/scripts/node_census.py"  # a path',
        "tests/test_string.py": 'helper = "review_verdict"',
        "tests/test_browser_plan.py": "import trusted_ci",
    }
    for path, source in sources.items():
        Path(path).write_text(source, encoding="utf-8")
    calls = []
    monkeypatch.setattr(os, "execlp", lambda *args: calls.append([arg for arg in args if arg.startswith("tests/")]))

    def replay(affected):
        monkeypatch.setenv("AFFECTED_UNIT_FILES", json.dumps(affected) if affected is not None else "")
        calls.clear()
        exec(script, {})
        return calls

    assert replay(None) == [["tests/test_import.py", "tests/test_path.py", "tests/test_string.py"]]
    assert replay(["tests/test_notes.py", "tests/test_path.py"]) == [["tests/test_path.py"]]
    assert replay(["tests/test_notes.py"]) == []
    assert replay([]) == []
    with pytest.raises(FileNotFoundError):
        replay(["tests/test_missing.py"])


def test_the_shard_clones_the_repository_once_with_the_protected_checkout_settings():
    steps = shard_job()["steps"]
    checkouts = [step for step in steps if step.get("uses", "").startswith("actions/checkout@")]
    # The protected default-branch clone and its bootstrap replacement share one path; every other revision is a worktree.
    assert [step.get("if") for step in checkouts] == [None, "steps.bootstrap.outputs.bootstrap == 'true'"]
    assert shard_job()["env"]["CI_SHALLOW_DEPTH"] == "16"
    protected_depth = ("${{ inputs.suite == 'unit' && inputs.bootstrap != 'true' && inputs.measurement != 'true' "
                       "&& (github.base_ref || github.ref_name) == github.event.repository.default_branch && env.CI_SHALLOW_DEPTH || 0 }}")
    for checkout, depth in zip(checkouts, (protected_depth, "0"), strict=True):
        assert checkout["with"]["path"] == ".trusted-controls"
        assert {key: checkout["with"][key] for key in ("fetch-depth", "persist-credentials", "submodules", "lfs")} == {
            "fetch-depth": depth, "persist-credentials": "false", "submodules": "false", "lfs": "false"}
    names = [step.get("name") for step in steps]
    pin = names.index("Pin the protected Checks controls")
    for name, bound in (("Add the candidate from the protected clone", "Bind the candidate to the triggering event"),
                        ("Add the census revision from the protected clone", "Bind the census revision to the triggering event")):
        assert pin < names.index(bound) < names.index(name)


def git_fixture(tmp_path, *, shallow=False, ancestors=0):
    env = {**os.environ, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Synthetic",
           "GIT_AUTHOR_EMAIL": "synthetic@example.invalid", "GIT_COMMITTER_NAME": "Synthetic",
           "GIT_COMMITTER_EMAIL": "synthetic@example.invalid"}

    def git(*args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()

    origin = tmp_path / "origin"
    origin.mkdir()
    git("init", "-q", "-b", "main", cwd=origin)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=origin)
    transport = origin / ".github/scripts/ci_artifacts.py"
    transport.parent.mkdir(parents=True)
    for index in range(ancestors):
        git("commit", "-q", "--allow-empty", "-m", f"ancestor {index}", cwd=origin)
    commits = []
    for version in ("base", "head"):
        transport.write_text(f"print('{version}')\n", encoding="utf-8")
        git("add", "-A", cwd=origin)
        git("commit", "-q", "-m", version, cwd=origin)
        commits.append(git("rev-parse", "HEAD", cwd=origin))
    # A pull request merge commit lies outside every branch the protected clone fetched.
    transport.write_text("print('merge')\n", encoding="utf-8")
    git("add", "-A", cwd=origin)
    tree = git("write-tree", cwd=origin)
    merge = git("commit-tree", tree, "-p", commits[1], "-m", "merge", cwd=origin)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    git("clone", "-q", "--no-local", *(["--depth=1"] if shallow else []), str(origin), ".trusted-controls", cwd=workspace)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "sleep").write_text("#!/bin/sh\n", encoding="utf-8")
    (stubs / "sleep").chmod(0o755)
    env.update({"GITHUB_WORKSPACE": str(workspace), "RUNNER_TEMP": str(tmp_path), "CI_FETCH_REVISION": shard_job()["env"]["CI_FETCH_REVISION"],
                "CI_SHALLOW_DEPTH": shard_job()["env"]["CI_SHALLOW_DEPTH"],
                "CENSUS_BASE_DIR": str(workspace / ".base-census"), "GITHUB_SHA": commits[1],
                "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"})
    return workspace, env, git, commits, merge


def run_shard_step(name, workspace, env):
    step = next(step for step in shard_job()["steps"] if step.get("name") == name)
    assert step["working-directory"] == "."
    return subprocess.run(["bash", "-e", "-c", step["run"]], cwd=workspace, env=env, capture_output=True, text=True,
                          timeout=60)


@pytest.mark.parametrize("census_kind", ["base", "head", "merge", "measurement"])
def test_shard_revisions_are_exact_worktrees_of_the_protected_clone(tmp_path, census_kind):
    workspace, env, git, (base, head), merge = git_fixture(tmp_path)
    census = {"base": base, "head": head, "merge": merge, "measurement": ""}[census_kind]
    env.update({"CANDIDATE": merge, "CENSUS": census, "CENSUS_BASE_SHA": census, "WORKFLOW_SHA": merge})
    for name in ("Add the candidate from the protected clone", "Add the census revision from the protected clone",
                 "Verify the census worktree", "Load artifact transport from the workflow commit"):
        result = run_shard_step(name, workspace, env)
        assert result.returncode == 0, result.stdout + result.stderr
    assert git("rev-parse", "HEAD", cwd=workspace / "candidate") == merge
    assert git("status", "--porcelain", cwd=workspace / "candidate") == ""
    # A root measurement has no census base and keeps the event commit.
    assert git("rev-parse", "HEAD", cwd=workspace / ".base-census") == (census or head)
    assert (workspace / ".artifact-transport/.github/scripts/ci_artifacts.py").read_text() == "print('merge')\n"
    assert sorted(path.name for path in (workspace / ".artifact-transport").rglob("*") if path.is_file()) == [
        "ci_artifacts.py"]


def test_an_identical_pr_census_base_reuses_the_verified_checkout(tmp_path):
    workspace, env, git, (base, head), _ = git_fixture(tmp_path)
    clone = workspace / ".trusted-controls"
    git("switch", "-q", "--detach", base, cwd=clone)
    # Without a reachable origin, any fetch fails: the verified clone alone must provide the census base.
    git("remote", "set-url", "origin", str(tmp_path / "missing-origin"), cwd=clone)
    env["CENSUS"] = env["CENSUS_BASE_SHA"] = git("rev-parse", "HEAD", cwd=clone)
    result = run_shard_step("Add the census revision from the protected clone", workspace, env)
    assert result.returncode == 0, result.stderr
    result = run_shard_step("Verify the census worktree", workspace, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert git("rev-parse", "HEAD", cwd=workspace / ".base-census") == base
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=workspace / ".base-census")
    assert Path(common).resolve() == (clone / ".git").resolve()


@pytest.mark.parametrize("revision, message", [
    ("HEAD", "Revision is not a full commit SHA"),
    ("main", "Revision is not a full commit SHA"),
    ("f" * 40, "Revision fetch failed in 3 attempts"),
])
def test_shard_revisions_refuse_names_and_unknown_commits(tmp_path, revision, message):
    workspace, env, git, _, _ = git_fixture(tmp_path)
    env["CANDIDATE"] = revision
    result = run_shard_step("Add the candidate from the protected clone", workspace, env)
    assert result.returncode != 0
    assert message in result.stdout
    assert not (workspace / "candidate").exists()


def test_impact_coverage_keeps_the_default_coverage_core(tmp_path):
    # Measured 2026-12-08 with coverage 7.13.3 and Python 3.13.5: COVERAGE_CORE=sysmon records a line shared by several
    # tests only under the first test's context, with no warning, so impact selection would miss the later tests.
    for path in [*(ROOT / ".github/workflows").glob("*.yml"), ROOT / "pyproject.toml"]:
        assert "COVERAGE_CORE" not in path.read_text(encoding="utf-8"), path
    assert "core" not in tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["coverage"]["run"]
    (tmp_path / "shared.py").write_text("def shared(value):\n    return value + 1\n", encoding="utf-8")
    (tmp_path / "test_shared.py").write_text(
        "import shared\n\ndef test_first():\n    assert shared.shared(1) == 2\n\n"
        "def test_second():\n    assert shared.shared(2) == 3\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    env = {**os.environ, "COVERAGE_FILE": str(tmp_path / "coverage"), "PYTHONPATH": str(tmp_path)}
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_PLUGINS", None)
    # The same capture flags as trusted_ci.py impact recording.
    subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-n", "0", "--cov=shared",
                    "--cov-context=test", "--cov-report=", "test_shared.py"],
                   cwd=tmp_path, env=env, check=True, capture_output=True, timeout=120)
    from coverage import CoverageData
    data = CoverageData(basename=str(tmp_path / "coverage"))
    data.read()
    measured, = [name for name in data.measured_files() if name.endswith("shared.py")]
    assert sorted(data.contexts_by_lineno(measured)[2]) == ["test_shared.py::test_first|run", "test_shared.py::test_second|run"]


@pytest.mark.parametrize("revision", ["local", "missing", "invalid", "absent-base"])
def test_ci_candidate_reuses_full_history_and_fails_closed(tmp_path, revision):
    workspace, env, git, (base, head), merge = git_fixture(tmp_path)
    clone = workspace / ".trusted-controls"
    jobs = yaml.load((ROOT / ".github/workflows/ci.yml").read_bytes(), Loader=yaml.BaseLoader)["jobs"]
    for job in ("checks", "static", "ci-gate"):
        assert not any(step.get("with", {}).get("path") == "candidate" for step in jobs[job]["steps"])
    step = checks_steps()["Add the candidate from the protected clone"]
    assert checks_steps("static")[step["name"]] == step
    for name in ("Load candidate history for independent review", "Add the affected unit candidate"):
        assert checks_steps("ci-gate")[name]["run"] == step["run"]
    if revision == "local":
        git("remote", "remove", "origin", cwd=clone)
    if revision == "missing":
        assert git("rev-list", "--all", cwd=clone).splitlines() == [head, base]
        assert subprocess.run(["git", "cat-file", "-e", merge], cwd=clone, env=env).returncode != 0
    sha = {"local": head, "invalid": "HEAD"}.get(revision, merge)
    output = tmp_path / "output"
    env.update(GITHUB_EVENT_NAME="pull_request", PR_BASE="0" * 40 if revision == "absent-base" else base,
               PR_HEAD=head, CANDIDATE_SHA=sha, GITHUB_OUTPUT=str(output))
    result = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=clone, env=env,
                            capture_output=True, text=True, timeout=30)
    assert git("rev-parse", "HEAD", cwd=clone) == head
    candidate = workspace / "candidate"
    if revision in ("invalid", "absent-base"):
        assert result.returncode and not candidate.exists() and not output.exists()
        assert ("Invalid commit SHA" if revision == "invalid" else "failed in 3 attempts") in result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert output.read_text() == f"commit={sha}\n"
        assert git("rev-parse", "HEAD", cwd=candidate) == sha
        assert git("merge-base", base, sha, cwd=candidate) == base
        assert git("rev-parse", "--is-shallow-repository", cwd=candidate) == "false"


@pytest.mark.parametrize("pin", ["current", "older", "unrelated", "invalid"])
def test_shallow_controls_deepen_only_for_missing_ancestry(tmp_path, pin):
    workspace, env, git, (base, head), merge = git_fixture(tmp_path, shallow=True)
    clone = workspace / ".trusted-controls"
    job = shard_job()
    step = next(step for step in job["steps"] if step.get("name") == "Pin the protected Checks controls")
    revision = {"current": head, "older": base, "unrelated": merge, "invalid": "HEAD"}[pin]
    env.update(CHECKS_CONTROLS=revision, CI_FULL_HISTORY=job["env"]["CI_FULL_HISTORY"])
    result = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=clone, env=env, capture_output=True, timeout=30)
    assert (result.returncode == 0) == (pin in ("current", "older"))
    assert git("rev-parse", "HEAD", cwd=clone) == (base if pin == "older" else head)
    assert git("rev-parse", "--is-shallow-repository", cwd=clone) == (
        "true" if pin in ("current", "invalid") else "false")


@pytest.mark.parametrize("failure", ["fetch", "wrong_revision", "unrelated_clone"])
def test_census_join_rejects_failed_or_incorrect_background_setup(tmp_path, failure):
    workspace, env, git, (base, head), _ = git_fixture(tmp_path)
    env.update(CENSUS=head, CENSUS_BASE_SHA=base if failure == "wrong_revision" else head)
    gate = tmp_path / "fetch-release"
    os.mkfifo(gate)
    env["CI_FETCH_REVISION"] = 'read -r signal < "$RUNNER_TEMP/fetch-release" || exit 1\n' + (
        "echo 'fetch failed' >&2; exit 23" if failure == "fetch" else env["CI_FETCH_REVISION"]
    )
    with os.fdopen(os.open(gate, os.O_RDWR), "w") as release:
        launch = run_shard_step("Add the census revision from the protected clone", workspace, env)
        assert launch.returncode == 0, launch.stderr
        assert not (tmp_path / "ci-census/status").exists()
        if failure == "unrelated_clone":
            git("clone", "-q", str(tmp_path / "origin"), "other", cwd=workspace)
            env["CENSUS_BASE_DIR"] = str(workspace / "other")
        release.write("continue\n")
        release.flush()
        result = run_shard_step("Verify the census worktree", workspace, env)
    assert result.returncode != 0
    if failure == "fetch":
        assert result.returncode == 23 and "fetch failed" in result.stderr


def test_shallow_census_fetches_the_historical_verdict_fixture(tmp_path):
    workspace, env, git, (base, head), _ = git_fixture(
        tmp_path, shallow=True, ancestors=int(shard_job()["env"]["CI_SHALLOW_DEPTH"])
    )
    root = git("rev-list", "--max-parents=0", base, cwd=tmp_path / "origin")
    tests = workspace / ".trusted-controls/tests"
    tests.mkdir(parents=True)
    (tests / "test_known_failures.py").write_text(f'PRE_QUARANTINE_DEV = "{base}"\nraise AssertionError\n')
    env["CENSUS"] = env["CENSUS_BASE_SHA"] = head
    result = run_shard_step("Add the census revision from the protected clone", workspace, env)
    assert result.returncode == 0, result.stderr
    result = run_shard_step("Verify the census worktree", workspace, env)
    assert result.returncode == 0, result.stderr
    clone = workspace / ".trusted-controls"
    assert git("rev-list", "--max-parents=0", base, cwd=clone) == root
    assert git("show", base + ":.github/scripts/ci_artifacts.py", cwd=clone) == "print('base')"


def run_postgres_prefetch(tmp_path, env, token="synthetic", actor="tester"):
    steps = shard_job()["steps"]
    guard = next(step for step in steps if step.get("id") == "postgres-auth-clean")
    subprocess.run(["bash", "-e", "-c", steps[1]["run"]],
                   env={**env, "GITHUB_ACTOR": actor, "GHCR_TOKEN": token}, check=True, timeout=5)
    subprocess.run(["bash", "-e", "-c", guard["run"]], env=env, check=True, timeout=8)
    assert not (tmp_path / "ci-postgres-image/auth").exists()
    assert "synthetic" not in (tmp_path / "ci-postgres-image/pull.log").read_text()


def test_postgres_cache_hit_skips_registry_access(tmp_path):
    _, _, env = shard_postgres_harness(tmp_path, """
test -z "${GHCR_TOKEN:-}"
echo "$1" >> "$RUNNER_TEMP/operations"
test "$*" = "image inspect $CI_POSTGRES_IMAGE"
""", prefetched=False)
    run_postgres_prefetch(tmp_path, env)
    assert (tmp_path / "operations").read_text().splitlines() == ["image"]
    assert (tmp_path / "ci-postgres-image/status").read_text().strip() == "0"


def test_postgres_prefetch_never_falls_back_to_anonymous_access(tmp_path):
    _, _, env = shard_postgres_harness(tmp_path, """
if [ "$1" != image ]; then touch "$RUNNER_TEMP/registry-access"; fi
exit 1
""", prefetched=False)
    run_postgres_prefetch(tmp_path, env, token="")
    assert not (tmp_path / "registry-access").exists()
    assert (tmp_path / "ci-postgres-image/status").read_text().strip() != "0"


def test_postgres_prefetch_blocks_candidate_when_auth_remains(tmp_path):
    state = tmp_path / "ci-postgres-image"
    (state / "auth").mkdir(parents=True)
    (state / "status").write_text("0\n")
    guard = next(step for step in shard_job()["steps"] if step.get("id") == "postgres-auth-clean")
    result = subprocess.run(["bash", "-e", "-c", guard["run"]], timeout=5,
                            env={**os.environ, "RUNNER_TEMP": str(tmp_path), "CI_POSTGRES_STARTUP_SECONDS": "1"})
    assert result.returncode == 1
    assert not (state / "wait").exists()
    assert not (state / "auth").exists()


@pytest.mark.parametrize("failure", ["none", "pull", "login"], ids=["0", "1", "login"])
def test_prefetch_status_controls_container_creation(tmp_path, failure):
    # Approved fork PRs have the read-only workflow token and no repository secrets.
    ci = yaml.load((ROOT / ".github/workflows/ci.yml").read_bytes(), Loader=yaml.BaseLoader)
    assert "pull_request" in ci["on"] and "pull_request_target" not in ci["on"]
    assert shard_job()["if"] == "vars.HOSTED_CI_ENABLED == 'true' && !github.event.repository.private"
    start, wait, env = shard_postgres_harness(tmp_path, """
case "$1" in
  image) exit 1 ;;
  login) test -z "${GHCR_TOKEN:-}"
         test "$*" = "login ghcr.io --username fork-contributor --password-stdin"
         read -r value
         test "$value" = synthetic
         echo 'synthetic registry response' >&2
         test "$DOCKER_CONFIG" = "$RUNNER_TEMP/ci-postgres-image/auth"
         touch "$DOCKER_CONFIG/config.json" "$RUNNER_TEMP/login"
         test "$FAILURE" != login ;;
  pull) test "$*" = "pull --quiet --platform linux/amd64 $CI_POSTGRES_IMAGE"
        echo 'synthetic registry response' >&2
        test -z "${GHCR_TOKEN:-}"
        test -f "$DOCKER_CONFIG/config.json"
        touch "$RUNNER_TEMP/pulled"
        test "$FAILURE" != pull ;;
  run) touch "$RUNNER_TEMP/created"; echo synthetic-container ;;
  port) echo 127.0.0.1:54321 ;;
  exec) exit 0 ;;
  *) exit 2 ;;
esac
""", prefetched=False)
    status = int(failure != "none")
    env["FAILURE"] = failure
    env["CI_POSTGRES_PULL"] = 'function sleep { :; }\n' + env["CI_POSTGRES_PULL"]
    env.update(GITHUB_EVENT_NAME="pull_request", GITHUB_HEAD_REF="contribution", GITHUB_REF="refs/pull/1/merge")
    run_postgres_prefetch(tmp_path, env, actor="fork-contributor")
    assert (tmp_path / "login").exists()
    assert (tmp_path / "pulled").exists() == (failure != "login")
    assert not (tmp_path / "created").exists()
    subprocess.run(["bash", "-e", "-c", start], env=env, check=True, timeout=10)
    result = subprocess.run(["bash", "-e", "-c", wait], env=env, capture_output=True, timeout=10)
    assert result.returncode == status, result.stdout + result.stderr
    assert (tmp_path / "created").exists() == (status == 0)
    assert (tmp_path / "ci-postgres-image/status").read_text().strip() == str(status)


@pytest.mark.parametrize("wrong_head", [False, True])
def test_shallow_pr_census_deepens_before_verifying_the_merge_parents(tmp_path, wrong_head):
    workspace, env, git, (base, head), other = git_fixture(tmp_path, shallow=True)
    clone = workspace / ".trusted-controls"
    origin = tmp_path / "origin"
    candidate = git("commit-tree", "HEAD^{tree}", "-p", base, "-p", other, "-m", "PR", cwd=origin)
    git("fetch", "--depth=2", "origin", candidate, cwd=clone)
    git("worktree", "add", "--detach", "../candidate", candidate, cwd=clone)
    assert git("rev-parse", "--is-shallow-repository", cwd=clone) == "true"
    (clone / ".github/scripts/trusted_ci.py").symlink_to(ROOT / ".github/scripts/trusted_ci.py")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({
        "repository": {"id": 1459752401, "full_name": "ShiftEZ-ai/shiftez-clinical", "default_branch": "main"},
        "pull_request": {"base": {"sha": base, "ref": "main"}, "head": {"sha": head if wrong_head else other}},
    }))
    job = shard_job()
    output = tmp_path / "output"
    env.update(GITHUB_SHA=candidate, GITHUB_EVENT_PATH=str(event), GITHUB_EVENT_NAME="pull_request",
               GITHUB_OUTPUT=str(output), EVENT_BASE=base, TARGET="main", SHARD_LOCAL_WEB="true", MEASUREMENT="false",
               CENSUS_BASE_SHA=base, CI_FULL_HISTORY=job["env"]["CI_FULL_HISTORY"], TRUSTED_BOOTSTRAP="false")
    step = next(step for step in job["steps"] if step.get("id") == "event-census")
    result = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=workspace / "candidate", env=env,
                            capture_output=True, text=True, timeout=30)
    assert git("rev-parse", "--is-shallow-repository", cwd=clone) == "false"
    if wrong_head:
        assert result.returncode and "event head second" in result.stderr
        assert not output.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert output.read_text().strip() == f"census={base}"
