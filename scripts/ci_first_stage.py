"""Plan the first stage of a full pull request run: a tight canary with the tests most likely to fail.

The stage only adds work in front of the full suite, which is planned without it and runs every test. So a poor choice here
costs time and never coverage. Two fixed rules share the budget: recent failures from the 24h shared ledger (main + recent
same-repo PR runs + same-PR hints), then changed-file direct tests and the tests closest to the change by git text.
Standard library only, as in ci_select_tests.py."""
import argparse
import ast
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
import http.client
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ci_shard_tests import (  # noqa: E402
    _is_fixture_fn, allocate, durations, estimate_unrecorded, is_browser, item_names, pack, shard_bucket,
    source_needs_postgres, worker_count,
)

SHARD_SECONDS = 120  # Of tests for each core of a shard in the legacy multi-shard first stage.
FILE_SECONDS = 3  # What opening a test file costs a shard: 0.75s on each of four cores.
# What a shard costs besides its tests, and the time of a planned second of tests (1,600 shards, December 2026).
START_SECONDS, SECONDS_PER_PLANNED = 70, 0.9
FAILED_SHARE = 0.3  # Legacy budget share for failed tests. Unused room rolls to the next rule.
BROAD_FAILURE = 150  # A run that failed more tests than this was broken as a whole, and says nothing about one test.
NODE = re.compile(r"(tests/[\w/]+\.py)::(\w+)")
_NODE_PATH_RE, _NODE_NAME_RE = re.compile(r"^tests/[\w/]+\.py\Z"), re.compile(r"^\w+\Z")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")

# 24h shared failure ledger defaults and strict safety bounds.
LEDGER_VERSION, LEDGER_FILENAME = 1, "shared-failure-ledger.json"
LEDGER_FILENAMES = (LEDGER_FILENAME, "failed-ledger.json")
LEDGER_TTL_SECONDS, MAX_LEDGER_RUNS, MAX_ARTIFACT_BYTES, MAX_FUTURE_SKEW_SECONDS = 24 * 3600, 200, 1_000_000, 300

# Tier 0 Canary tight budget defaults (<= 45-60s test time per core, 1-2 parallel shards, ~1-2 runner-min).
CANARY_SHARD_SECONDS, CANARY_MIN_SHARD_SECONDS, CANARY_MAX_SHARD_SECONDS = 45, 15, 60
CANARY_MAX_SHARDS, CANARY_MAX_MINUTES, CANARY_FAILED_SHARE = 2, 4.0, 0.7
CANARY_MIN_SIGNAL = 0.02  # Above unrelated 1/(1+99)=0.01 baseline so zero-signal filler never opens an extra shard.

# Recency and source priority weights for the 24h shared failure ledger.
SAME_BRANCH_WEIGHT, MAIN_FAILURE_WEIGHT, CROSS_PR_FAILURE_WEIGHT = 1000.0, 200.0, 50.0
MAIN_OVERLAP_WEIGHT, CROSS_PR_OVERLAP_WEIGHT, RECENCY_HALF_LIFE_HOURS = 50.0, 25.0, 6.0

# Bounded GitHub Actions REST API settings for fetching the 24h shared failure ledger.
GITHUB_API_BASE = "https://api.github.com"
API_TIMEOUT_SECONDS, API_TRANSIENT_RETRIES, API_RETRY_BASE_SECONDS, API_RETRY_MAX_BACKOFF = 10.0, 3, 0.25, 2.0
MAX_API_CALLS, MAX_MAIN_RUNS, MAX_PR_RUNS, MAX_SAME_BRANCH_RUNS = 30, 5, 7, 3
MAX_ARTIFACTS_PER_RUN, MAX_FETCH_WALL_SECONDS = 15, 25.0
TRANSIENT_HTTP_CODES, REDIRECT_HTTP_CODES = frozenset({429, 500, 502, 503, 504}), frozenset({301, 302, 303, 307, 308})


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Stop redirects so Authorization headers are never forwarded to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_DEFAULT_OPENER = urllib.request.build_opener(_NoRedirect)


def _utc_now(now=None):
    if now is None:
        return datetime.now(UTC)
    if isinstance(now, datetime):
        return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(now, tz=UTC)
    parsed_dt = _parse_utc(now)
    if parsed_dt is None:
        raise ValueError(f"Unsupported timestamp: {now!r}")
    return parsed_dt


def _parse_utc(value):
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed_dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed_dt.astimezone(UTC) if parsed_dt.tzinfo else parsed_dt.replace(tzinfo=UTC)


def _format_utc(dt):
    return _utc_now(dt).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _valid_node_pair(item):
    if isinstance(item, str):
        match = NODE.search(item)
        if not match:
            return None
        path, name = match.group(1), match.group(2)
    elif isinstance(item, (list, tuple)) and len(item) == 2 and all(isinstance(part, str) for part in item):
        path, name = item
    else:
        return None
    return (path, name) if _NODE_PATH_RE.match(path) and _NODE_NAME_RE.match(name) else None


def _is_within_ttl(completed_at, now, max_age_seconds):
    return -MAX_FUTURE_SKEW_SECONDS <= (now - completed_at).total_seconds() <= max_age_seconds


def is_fork_pr(*, is_fork=False, head_repository_id=None, base_repository_id=None, event_path=None):
    """Fail-closed fork PR check using explicit flags, repository IDs, and GITHUB_EVENT_PATH."""
    if is_fork:
        return True
    head_id = str(head_repository_id).strip() if head_repository_id not in (None, "") else ""
    base_id = str(base_repository_id).strip() if base_repository_id not in (None, "") else ""
    if head_id and base_id and head_id != base_id:
        return True
    if event_path:
        try:
            payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        if not isinstance(payload, dict):
            return True
        if "pull_request" in payload:
            pr = payload.get("pull_request")
            if not isinstance(pr, dict):
                return True
            head_repo = pr.get("head", {}).get("repo") if isinstance(pr.get("head"), dict) else None
            base_repo = pr.get("base", {}).get("repo") if isinstance(pr.get("base"), dict) else None
            if (
                not isinstance(head_repo, dict) or not isinstance(base_repo, dict)
                or head_repo.get("fork") is True
                or head_repo.get("id") in (None, "") or base_repo.get("id") in (None, "")
                or str(head_repo["id"]) != str(base_repo["id"])
            ):
                return True
    return False


def normalize_ledger_run(entry, *, now=None, max_age_seconds=LEDGER_TTL_SECONDS):
    """Validate and normalize one shared-ledger run entry, or return None if invalid, stale, or too broad."""
    if not isinstance(entry, dict):
        return None
    now_dt = _utc_now(now)
    completed = _parse_utc(entry.get("completed_at") or entry.get("updated_at") or entry.get("created_at"))
    if completed is None or not _is_within_ttl(completed, now_dt, max_age_seconds):
        return None
    raw_failed = entry.get("failed")
    if not isinstance(raw_failed, (list, tuple, set)):
        return None
    failed_pairs = sorted({pair for item in raw_failed if (pair := _valid_node_pair(item)) is not None})
    if not failed_pairs or len(failed_pairs) > BROAD_FAILURE:
        return None
    run_id = entry.get("run_id")
    if not isinstance(run_id, int) or isinstance(run_id, bool):
        try:
            run_id = int(str(run_id))
        except (TypeError, ValueError):
            run_id = 0
    raw_changed = entry.get("changed")
    changed = sorted({p for p in raw_changed if isinstance(p, str) and p and ".." not in p}) if isinstance(raw_changed, (list, tuple, set)) else []
    return {
        "run_id": run_id, "event": str(entry.get("event") or "pull_request"), "branch": str(entry.get("branch") or ""),
        "completed_at": _format_utc(completed), "changed": changed, "failed": [[p, n] for p, n in failed_pairs],
    }


def merge_ledger(existing, incoming, *, now=None, max_age_seconds=LEDGER_TTL_SECONDS, max_runs=MAX_LEDGER_RUNS,
                 api_calls=0, fetched_runs=0, degraded_reason=None):
    """Merge existing and incoming runs, prune entries older than max_age_seconds, and keep deterministic newest-first order."""
    now_dt = _utc_now(now)
    existing_runs = existing.get("runs", []) if isinstance(existing, dict) else list(existing or ())
    incoming_runs = incoming.get("runs", []) if isinstance(incoming, dict) else list(incoming or ())
    by_key = {}
    for idx, raw in enumerate((*existing_runs, *incoming_runs)):
        normalized = normalize_ledger_run(raw, now=now_dt, max_age_seconds=max_age_seconds)
        if normalized is None:
            continue
        key = ("id", normalized["run_id"]) if normalized["run_id"] > 0 else ("anon", normalized["completed_at"], normalized["branch"], idx)
        if key not in by_key or normalized["completed_at"] >= by_key[key]["completed_at"]:
            by_key[key] = normalized
    ordered = sorted(
        by_key.values(),
        key=lambda run: (_parse_utc(run["completed_at"]) or datetime.min.replace(tzinfo=UTC), run["run_id"], run["branch"]),
        reverse=True,
    )[:max_runs]
    return {
        "version": LEDGER_VERSION, "generated_at": _format_utc(now_dt), "ttl_seconds": int(max_age_seconds), "runs": ordered,
        "meta": {"api_calls": int(api_calls), "fetched_runs": int(fetched_runs), "degraded_reason": degraded_reason},
    }


def read_ledger(source, *, now=None, max_age_seconds=LEDGER_TTL_SECONDS):
    """Read normalized, non-expired runs from a ledger dict, JSON file, or directory containing a shared ledger."""
    if not source:
        return []
    now_dt = _utc_now(now)
    if isinstance(source, dict):
        return merge_ledger(source, (), now=now_dt, max_age_seconds=max_age_seconds)["runs"]
    path = Path(source)
    if path.is_dir():
        runs = [r for name in LEDGER_FILENAMES if (path / name).is_file()
                for r in read_ledger(path / name, now=now_dt, max_age_seconds=max_age_seconds)]
        return merge_ledger((), runs, now=now_dt, max_age_seconds=max_age_seconds)["runs"] if runs else []
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"::warning::Ignored unreadable shared failure ledger {path.name}: {type(error).__name__}")
        return []
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        print(f"::warning::Ignored malformed shared failure ledger {path.name}")
        return []
    return merge_ledger(data, (), now=now_dt, max_age_seconds=max_age_seconds)["runs"]


def write_ledger(path, ledger):
    """Atomically write the shared failure ledger JSON."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(ledger, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def _read_legacy_failed_files(directory):
    if not directory or not (root := Path(directory)).is_dir():
        return set()
    found = defaultdict(set)
    for path in sorted(root.rglob("failed-nodeids-*.txt")):
        try:
            with path.open(encoding="utf-8", errors="replace") as file:
                found[path.relative_to(root).parts[0]].update(NODE.findall(file.read(MAX_ARTIFACT_BYTES)))
        except OSError as error:
            print(f"::warning::Ignored a list of failed tests: {type(error).__name__}")
    return {test for tests in found.values() if len(tests) <= BROAD_FAILURE for test in tests}


def read_failed(directory, *, now=None, max_age_seconds=LEDGER_TTL_SECONDS):
    """The (file, test) pairs from failed-nodeids-* lists and any 24h shared failure ledger below this directory.

    The lists come from pull requests and main runs, so anything that does not look like a test is ignored."""
    found = _read_legacy_failed_files(directory)
    found.update((pair[0], pair[1]) for run in read_ledger(directory, now=now, max_age_seconds=max_age_seconds) for pair in run["failed"])
    return found


def score_failed_ledger(runs, *, now=None, branch=None, changed=(), max_age_seconds=LEDGER_TTL_SECONDS):
    """Score (file, test) pairs from a 24h shared ledger by source priority, recency, frequency, and change overlap."""
    now_dt, changed_set, scores = _utc_now(now), set(changed), defaultdict(float)
    for raw in runs or ():
        run = normalize_ledger_run(raw, now=now_dt, max_age_seconds=max_age_seconds)
        if run is None:
            continue
        age_hours = max(0.0, (now_dt - _parse_utc(run["completed_at"])).total_seconds() / 3600.0)
        recency = math.exp(-age_hours / RECENCY_HALF_LIFE_HOURS)
        same_branch = bool(branch and run["branch"] == branch)
        from_main = run["event"] == "push" or run["branch"] == "main"
        overlap = (len(set(run["changed"]) & changed_set) / len(changed_set)) if changed_set and run["changed"] else 0.0
        if same_branch:
            weight = SAME_BRANCH_WEIGHT * recency
        elif from_main:
            weight = MAIN_FAILURE_WEIGHT * recency + MAIN_OVERLAP_WEIGHT * overlap
        else:
            weight = CROSS_PR_FAILURE_WEIGHT * recency + CROSS_PR_OVERLAP_WEIGHT * overlap
        for path, name in run["failed"]:
            scores[(path, name)] += weight
    return dict(scores)


def read_failed_weights(source, *, now=None, branch=None, changed=(), max_age_seconds=LEDGER_TTL_SECONDS):
    """Return weighted failure scores from a ledger dict, file, directory, weighted dict, or plain set."""
    if not source:
        return {}
    if isinstance(source, dict):
        if "runs" in source and isinstance(source.get("runs"), list):
            return score_failed_ledger(source["runs"], now=now, branch=branch, changed=changed, max_age_seconds=max_age_seconds)
        return {pair: float(val) for key, val in source.items()
                if (pair := _valid_node_pair(key)) is not None and isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0}
    if isinstance(source, (set, frozenset, list, tuple)):
        return {pair: 1.0 for item in source if (pair := _valid_node_pair(item)) is not None}
    path, weights = Path(source), defaultdict(float)
    for pair in _read_legacy_failed_files(path):
        weights[pair] += SAME_BRANCH_WEIGHT
    for pair, val in score_failed_ledger(
        read_ledger(path, now=now, max_age_seconds=max_age_seconds), now=now, branch=branch, changed=changed,
        max_age_seconds=max_age_seconds,
    ).items():
        weights[pair] += val
    return dict(weights)


def _extract_failed_from_zip(raw_bytes):
    found = set()
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as archive:
            remaining = MAX_ARTIFACT_BYTES
            for info in archive.infolist():
                if info.is_dir() or remaining <= 0 or not Path(info.filename).name.startswith("failed-nodeids-"):
                    continue
                with archive.open(info, "r") as handle:
                    chunk = handle.read(remaining + 1)[:remaining]
                remaining -= len(chunk)
                found.update(NODE.findall(chunk.decode("utf-8", errors="replace")))
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError, ValueError, RuntimeError, NotImplementedError):
        return set()
    return found


def _is_rate_limited(code, headers, body_bytes):
    return code == 429 or (code == 403 and (
        bool(headers and str(headers.get("X-RateLimit-Remaining", "")).strip() == "0") or b"rate limit" in body_bytes.lower()
    ))


def _header_retry_after(headers):
    try:
        value = float(str(headers.get("Retry-After")).strip()) if headers and headers.get("Retry-After") is not None else None
    except ValueError:
        return None
    return value if value is not None and value >= 0 else None


def fetch_shared_ledger(
    repo, *, token=None, workflow="ci.yml", main_branch="main", head_ref=None, head_repository_id=None,
    base_repository_id=None, is_fork=False, event_path=None, existing=None, now=None,
    max_age_seconds=LEDGER_TTL_SECONDS, max_runs=MAX_LEDGER_RUNS, max_main_runs=MAX_MAIN_RUNS,
    max_pr_runs=MAX_PR_RUNS, max_same_branch_runs=MAX_SAME_BRANCH_RUNS, max_artifacts_per_run=MAX_ARTIFACTS_PER_RUN,
    max_api_calls=MAX_API_CALLS, timeout_seconds=API_TIMEOUT_SECONDS, max_retries=API_TRANSIENT_RETRIES,
    max_wall_seconds=MAX_FETCH_WALL_SECONDS, api_base=GITHUB_API_BASE, opener=None, sleep=time.sleep,
    monotonic=time.monotonic,
):
    """Fetch recent failed tests from main and recent same-repo PR runs within 24h, degrading gracefully on any error."""
    now_dt = _utc_now(now)
    existing_runs = read_ledger(existing, now=now_dt, max_age_seconds=max_age_seconds)

    def finish(fetched_runs=(), *, api_calls=0, degraded_reason=None):
        return merge_ledger(
            existing_runs, fetched_runs, now=now_dt, max_age_seconds=max_age_seconds, max_runs=max_runs,
            api_calls=api_calls, fetched_runs=len(fetched_runs), degraded_reason=degraded_reason,
        )

    if is_fork_pr(is_fork=is_fork, head_repository_id=head_repository_id, base_repository_id=base_repository_id, event_path=event_path):
        return finish(degraded_reason="fork_pr")
    if not token or not str(token).strip():
        return finish(degraded_reason="missing_token")
    if not isinstance(repo, str) or not _REPO_RE.match(repo):
        return finish(degraded_reason="invalid_repo")

    client, started = opener or _DEFAULT_OPENER, monotonic()
    state = {"api_calls": 0, "rate_limited": False, "degraded_reason": None}
    api_netloc = urllib.parse.urlsplit(api_base).netloc
    auth_headers = {
        "Accept": "application/vnd.github+json", "Authorization": f"Bearer {str(token).strip()}",
        "User-Agent": "shiftez-ci-first-stage", "X-GitHub-Api-Version": "2022-11-28",
    }

    def budget_ok():
        if state["rate_limited"]:
            return False
        if state["api_calls"] >= max_api_calls:
            state["degraded_reason"] = state["degraded_reason"] or "api_budget_exhausted"
            return False
        if monotonic() - started >= max_wall_seconds:
            state["degraded_reason"] = state["degraded_reason"] or "wall_budget_exhausted"
            return False
        return True

    def request_bytes(url, *, send_auth=True, allow_redirect=False):
        parsed_url = urllib.parse.urlsplit(url)
        if parsed_url.scheme != "https" or not parsed_url.netloc:
            state["degraded_reason"] = state["degraded_reason"] or "unsafe_url"
            return None
        https_target = f"{parsed_url.netloc}{parsed_url.path or '/'}" + (f"?{parsed_url.query}" if parsed_url.query else "")
        attach_auth = send_auth and parsed_url.netloc == api_netloc
        headers = dict(auth_headers) if attach_auth else {"User-Agent": "shiftez-ci-first-stage"}
        for attempt in range(max_retries + 1):
            if not budget_ok():
                return None
            state["api_calls"] += 1
            req = urllib.request.Request(f"https://{https_target}", headers=headers, method="GET")
            try:
                with client.open(req, timeout=timeout_seconds) as response:
                    return response.read(MAX_ARTIFACT_BYTES * 2)
            except urllib.error.HTTPError as error:
                code, resp_headers = error.code, error.headers
                try:
                    body = error.read(4096) if hasattr(error, "read") else b""
                except OSError:
                    body = b""
                finally:
                    error.close()
                if allow_redirect and code in REDIRECT_HTTP_CODES and resp_headers and resp_headers.get("Location"):
                    location = urllib.parse.urljoin(url, resp_headers.get("Location"))
                    loc_parts = urllib.parse.urlsplit(location)
                    if loc_parts.scheme != "https":
                        state["degraded_reason"] = state["degraded_reason"] or "unsafe_redirect"
                        return None
                    return request_bytes(location, send_auth=attach_auth and loc_parts.netloc == parsed_url.netloc, allow_redirect=False)
                rate_limited = _is_rate_limited(code, resp_headers, body)
                remaining_zero = bool(resp_headers and str(resp_headers.get("X-RateLimit-Remaining", "")).strip() == "0")
                if rate_limited and (code == 403 or remaining_zero):
                    state["rate_limited"], state["degraded_reason"] = True, "rate_limited"
                    print("::warning::GitHub API rate limit reached while fetching shared failure ledger; degrading gracefully.")
                    return None
                if code in TRANSIENT_HTTP_CODES and attempt < max_retries:
                    retry_after = _header_retry_after(resp_headers)
                    if code == 429 and retry_after is not None and retry_after > API_RETRY_MAX_BACKOFF:
                        state["rate_limited"], state["degraded_reason"] = True, "rate_limited"
                        print("::warning::GitHub API returned 429 with long Retry-After; degrading gracefully.")
                        return None
                    delay = retry_after if retry_after is not None else min(API_RETRY_MAX_BACKOFF, API_RETRY_BASE_SECONDS * (2 ** attempt))
                    if monotonic() - started + delay < max_wall_seconds:
                        sleep(delay)
                        continue
                state["rate_limited"] = state["rate_limited"] or rate_limited
                state["degraded_reason"] = "rate_limited" if rate_limited else (state["degraded_reason"] or f"http_{code}")
                print(f"::warning::GitHub API returned HTTP {code} while fetching shared failure ledger; degrading gracefully.")
                return None
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as error:
                if attempt < max_retries:
                    delay = min(API_RETRY_MAX_BACKOFF, API_RETRY_BASE_SECONDS * (2 ** attempt))
                    if monotonic() - started + delay < max_wall_seconds:
                        sleep(delay)
                        continue
                state["degraded_reason"] = state["degraded_reason"] or "network_error"
                print(f"::warning::GitHub API request failed ({type(error).__name__}); degrading gracefully.")
                return None
        return None

    def request_json(path, query=None):
        encoded = f"?{urllib.parse.urlencode(query)}" if query else ""
        raw = request_bytes(f"{api_base.rstrip('/')}/{path.lstrip('/')}{encoded}", send_auth=True, allow_redirect=False)
        if raw is None:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            state["degraded_reason"] = state["degraded_reason"] or "invalid_json"
            return None
        return data if isinstance(data, dict) else None

    def _is_same_repo_run(run):
        head_repo, base_repo = run.get("head_repository"), run.get("repository")
        if not isinstance(head_repo, dict) or head_repo.get("fork") is True:
            return False
        head_full_name = head_repo.get("full_name")
        if not isinstance(head_full_name, str) or head_full_name.lower() != repo.lower():
            return False
        head_id = head_repo.get("id")
        if isinstance(base_repo, dict) and base_repo.get("id") not in (None, ""):
            if head_id in (None, "") or str(head_id) != str(base_repo["id"]):
                return False
        if base_repository_id not in (None, ""):
            if head_id in (None, "") or str(head_id) != str(base_repository_id):
                return False
        return True

    def list_failed_runs(query, limit, *, require_same_repo=True):
        if limit <= 0 or not budget_ok():
            return []
        payload = request_json(f"repos/{repo}/actions/workflows/{urllib.parse.quote(workflow, safe='')}/runs", query)
        runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
        if not isinstance(runs, list):
            return []
        selected = []
        for run in runs:
            if not isinstance(run, dict) or run.get("conclusion") in (None, "success", "skipped", "neutral"):
                continue
            run_id = run.get("id")
            if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
                continue
            completed = _parse_utc(run.get("updated_at") or run.get("created_at"))
            if completed is None or not _is_within_ttl(completed, now_dt, max_age_seconds):
                continue
            if require_same_repo and not _is_same_repo_run(run):
                continue
            selected.append(run)
            if len(selected) >= limit:
                break
        return selected

    since, candidates = _format_utc(now_dt - timedelta(seconds=max_age_seconds)), {}
    queries = [
        ({"event": "push", "branch": main_branch, "status": "failure", "created": f">={since}",
          "per_page": min(100, max(10, max_main_runs * 3))}, max_main_runs, False),
        ({"event": "pull_request", "status": "failure", "created": f">={since}",
          "per_page": min(100, max(20, max_pr_runs * 3))}, max_pr_runs, True),
    ]
    for query, limit, same_repo in queries:
        for run in list_failed_runs(query, limit, require_same_repo=same_repo):
            candidates.setdefault(run["id"], run)
    if head_ref and max_same_branch_runs > 0 and not any(
        r.get("event") == "pull_request" and r.get("head_branch") == head_ref for r in candidates.values()
    ):
        for run in list_failed_runs(
            {"event": "pull_request", "branch": head_ref, "status": "failure", "created": f">={since}", "per_page": 10},
            max_same_branch_runs, require_same_repo=True,
        ):
            candidates.setdefault(run["id"], run)

    existing_ids = {run["run_id"] for run in existing_runs if run.get("run_id", 0) > 0}
    ordered_candidates = sorted(
        (run for run_id, run in candidates.items() if run_id not in existing_ids),
        key=lambda run: (_parse_utc(run.get("updated_at") or run.get("created_at")) or datetime.min.replace(tzinfo=UTC), run.get("id", 0)),
        reverse=True,
    )

    fetched = []
    for run in ordered_candidates:
        if not budget_ok():
            break
        run_id = run["id"]
        artifacts_payload = request_json(f"repos/{repo}/actions/runs/{run_id}/artifacts", {"per_page": 100})
        if not artifacts_payload or not isinstance(artifacts_payload.get("artifacts"), list):
            continue
        matching = [
            a for a in artifacts_payload["artifacts"]
            if isinstance(a, dict) and not a.get("expired") and isinstance(a.get("name"), str)
            and a["name"].startswith("failed-nodeids-") and isinstance(a.get("archive_download_url"), str)
        ][:max_artifacts_per_run]
        if not matching:
            continue
        run_failed = set()
        for artifact in matching:
            if not budget_ok():
                break
            raw_zip = request_bytes(artifact["archive_download_url"], send_auth=True, allow_redirect=True)
            if raw_zip:
                run_failed.update(_extract_failed_from_zip(raw_zip))
                if len(run_failed) > BROAD_FAILURE:
                    break
        if 0 < len(run_failed) <= BROAD_FAILURE:
            fetched.append({
                "run_id": int(run_id), "event": str(run.get("event") or "pull_request"),
                "branch": str(run.get("head_branch") or ""),
                "completed_at": _format_utc(run.get("updated_at") or run.get("created_at") or now_dt),
                "changed": [], "failed": [[p, n] for p, n in sorted(run_failed)],
            })

    return finish(fetched, api_calls=state["api_calls"], degraded_reason=state["degraded_reason"])


def parsed(source):
    """The syntax tree, or None for a file that only pytest can judge."""
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError):
        return None


def counted(tree):
    """The module-level functions and classes whose number of cases can be read from the source."""
    constants = {node.targets[0].id: node.value for node in tree.body
                 if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)}

    def listed(call):
        values = call.args[1] if len(call.args) > 1 else None
        values = constants.get(values.id) if isinstance(values, ast.Name) else values
        return isinstance(values, (ast.List, ast.Tuple, ast.Set)) and not any(isinstance(item, ast.Starred) for item in values.elts)

    return {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and all(listed(call) for call in ast.walk(node) if isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute) and call.func.attr == "parametrize")}


def test_seconds(path, source, tree, names, history, expected):
    """The expected seconds of each named test, or of the whole file under None. A test without a record gets the
    planner's estimate, or no limit when its number of cases is unknown: it may be thousands."""
    record = history["files"].get(path)
    items = record.get("items", {}) if record else {}
    if record and not names:
        return {None: record["seconds"]}
    if record and not items:
        return dict.fromkeys(names, record["seconds"] / len(names))
    missing = [name for name in names or () if name not in items]
    if names and not missing:
        return items
    guess = (estimate_unrecorded(source, expected(path), expected.case_seconds(path)) or {}).get("items", {})
    known = counted(tree) if missing else ()
    return {**items, **{name: guess.get(name, math.inf) if name in known else math.inf for name in missing}, None: math.inf}


def _failed_weight_map(failed):
    if not failed:
        return {}
    if isinstance(failed, dict):
        if "runs" in failed and isinstance(failed.get("runs"), list):
            return score_failed_ledger(failed["runs"])
        return {key: float(value) for key, value in failed.items() if value > 0}
    return {pair: 1.0 for pair in failed}


def choose(selection, changed, edited, failed, repository, history, words, seconds, *, max_test_seconds=SHARD_SECONDS,
           failed_share=FAILED_SHARE, per_bucket_seconds=None, min_score=0.0):
    """Map files to the seconds of each of their chosen tests, or of the whole file under None, within these seconds.

    edited holds the words of the changed lines outside the tests. failed may be a set of (path, name) pairs or a
    weighted dict from score_failed_ledger / read_failed_weights."""
    if seconds <= 0 or not selection:
        return {}
    expected = durations(history)
    sources = [path for path in changed if path not in repository.tests]
    named = {f"test_{Path(source).stem}" for source in sources}
    distances = repository.distances([path for path in sources if path.endswith(".py")])
    shared = Counter(word for path in selection for word in repository.words(path) & edited)
    weight = {word: math.log(len(selection) / count) ** 2 for word, count in shared.items() if count <= len(selection) / 10}
    tests = []
    for path in selection:
        source, distance = repository.text[path], distances.get(path, 99)
        base = 1e6 * (path in changed) + 40 * (Path(path).stem in named) + 20 * (distance == 1) + 1 / (1 + distance)
        tree = parsed(source)
        names = item_names(tree) if tree else None
        nodes = {node.name: node for node in tree.body if hasattr(node, "name")} if names else {}
        if names is not None:  # Pytest cannot run a fixture by its name. A file without other tests has nothing to offer.
            names = [name for name in names if not _is_fixture_fn(nodes[name])]
            if not names:
                continue
        lengths = test_seconds(path, source, tree, names, history, expected)
        near, lines = repository.words(path) & weight.keys(), source.splitlines()
        for name in names or [None]:
            node = nodes[name] if name and near else None
            found = words("\n".join(lines[node.lineno - 1:node.end_lineno])) & near if node else ()
            tests.append((base + 8 * sum(weight[word] for word in found), lengths[name], path, name))
    # A longer test would set the length of the whole stage. It runs in the full suite.
    tests = [test for test in tests if test[1] <= max_test_seconds]
    failed_weights = _failed_weight_map(failed)
    failed_file_weights = defaultdict(float)
    for (path, _), value in failed_weights.items():
        if value > failed_file_weights[path]:
            failed_file_weights[path] = value

    def failed_score(test):
        return failed_weights.get((test[2], test[3]), failed_file_weights.get(test[2], 0.0) if test[3] is None else 0.0)

    before = [test for test in tests if failed_score(test) > 0]
    related = [test for test in tests if test[0] >= min_score] if min_score > 0 else tests
    chosen, room, bucket_used = defaultdict(dict), 0.0, {"tests": 0.0, "browser": 0.0}
    passes = [
        (before, failed_share, failed_score, None if per_bucket_seconds is None else per_bucket_seconds * failed_share),
        (related, 1 - failed_share, lambda test: test[0], per_bucket_seconds),
    ]
    if per_bucket_seconds is not None and before:
        passes.append((before, 0.0, failed_score, per_bucket_seconds))
    for candidates, share, score, bucket_cap in passes:
        room += share * seconds
        for test in sorted(candidates, key=lambda test: (-score(test) / math.sqrt(test[1] + 1), test[2], test[3] or "")):
            _, length, path, name = test
            if name in chosen.get(path, ()):
                continue
            need = length + (0 if path in chosen else FILE_SECONDS)
            bucket = "browser" if is_browser(path) else "tests"
            if bucket_cap is not None and bucket_used[bucket] + need > bucket_cap:
                continue
            if need <= room:
                chosen[path][name] = length
                room -= need
                bucket_used[bucket] += need
    return dict(chosen)


def _clamp_canary_seconds(max_seconds):
    value = CANARY_SHARD_SECONDS if max_seconds is None else float(max_seconds)
    return max(CANARY_MIN_SHARD_SECONDS, min(CANARY_MAX_SHARD_SECONDS, value))


def choose_canary(selection, changed, edited, failed, repository, history, words, *, max_seconds=CANARY_SHARD_SECONDS,
                  cores=4, max_shards=CANARY_MAX_SHARDS, failed_share=CANARY_FAILED_SHARE, budget_seconds=None,
                  now=None, branch=None):
    """Select a tight <= 45-60s Tier 0 Canary prioritizing recent 24h shared failures + changed-file direct tests."""
    shard_cap = _clamp_canary_seconds(max_seconds)
    shards_cap = max(1, min(CANARY_MAX_SHARDS, int(max_shards)))
    per_bucket = shard_cap * cores
    total_budget = per_bucket * shards_cap if budget_seconds is None else min(float(budget_seconds), per_bucket * shards_cap)
    failed_weights = read_failed_weights(failed, now=now, branch=branch, changed=changed)
    chosen = choose(
        selection, changed, edited, failed_weights, repository, history, words, total_budget,
        max_test_seconds=shard_cap, failed_share=failed_share, per_bucket_seconds=min(per_bucket, total_budget),
        min_score=CANARY_MIN_SIGNAL,
    )
    if shards_cap == 1 and chosen:
        buckets = {("browser" if is_browser(path) else "tests") for path in chosen}
        if len(buckets) > 1:
            def bucket_priority(bucket):
                best = 0.0
                for path, names in chosen.items():
                    if ("browser" if is_browser(path) else "tests") == bucket:
                        for name in names:
                            w = failed_weights.get((path, name), 0.0)
                            best = max(best, (1e9 + w) if w > 0 else (1e6 if path in changed else 1.0))
                return (best, 1 if bucket == "tests" else 0)

            winner = max(buckets, key=bucket_priority)
            chosen = {path: names for path, names in chosen.items() if ("browser" if is_browser(path) else "tests") == winner}
    return chosen


def _pack_stage_shards(chosen, repository, history, cores, shard_seconds, max_shards, *, split_files=True):
    if not chosen or max_shards <= 0:
        return []
    needs, units = repository.needs(history), {"tests": [], "browser": []}
    for path, tests in sorted(chosen.items()):
        browser = is_browser(path)
        postgres, web = needs(path)
        postgres = postgres or source_needs_postgres(
            repository.text[path], path=path, read=needs._pg_read, _cache=needs._pg_cache, _fast=not browser,
        )
        pieces = [{"args": [path if name is None else f"{path}::{name}"], "seconds": length} for name, length in tests.items()]
        parts = pack(pieces, min(len(pieces), math.ceil(sum(tests.values()) / (shard_seconds * cores / 2)) or 1)) if split_files else [pieces]
        for part in parts:
            units["browser" if browser else "tests"].append({
                "args": [argument for piece in part for argument in piece["args"]], "depth": "full",
                "postgres": postgres, "web": web or browser,
                "seconds": sum(piece["seconds"] for piece in part) + FILE_SECONDS,
                "longest": max(piece["seconds"] for piece in part),
            })
    totals = [sum(unit["seconds"] for unit in units[bucket]) for bucket in units]
    active = sum(total > 0 for total in totals)
    if not active:
        return []
    counts = allocate(totals, max(active, worker_count(sum(totals), max_shards, shard_seconds, cores)))
    return [{**shard, "bucket": bucket} for bucket, count in zip(units, counts, strict=True)
            for shard in shard_bucket(units[bucket], count)]


def plan_canary(selection, changed, edited, failed_before, repository, history, words, cores, *,
                max_seconds=CANARY_SHARD_SECONDS, max_shards=CANARY_MAX_SHARDS, failed_share=CANARY_FAILED_SHARE,
                now=None, branch=None):
    """Plan a tight <= 45-60s Tier 0 Canary (1-2 parallel shards) from the 24h shared failure ledger and PR changes."""
    shard_cap, shards_cap = _clamp_canary_seconds(max_seconds), max(1, min(CANARY_MAX_SHARDS, int(max_shards)))
    chosen = choose_canary(
        selection, changed, edited, failed_before, repository, history, words, max_seconds=shard_cap, cores=cores,
        max_shards=shards_cap, failed_share=failed_share, now=now, branch=branch,
    )
    return _pack_stage_shards(chosen, repository, history, cores, shard_cap, shards_cap, split_files=False)


def _env_canary_seconds():
    raw = os.environ.get("CI_PR_FIRST_STAGE_SHARD_SECONDS", "").strip()
    if not raw:
        return None
    try:
        return _clamp_canary_seconds(float(raw))
    except ValueError:
        return None


def plan(minutes, selection, changed, edited, failed_before, repository, history, words, cores, *,
         now=None, branch=None, canary_seconds=None):
    """The shards of the first stage, each with the bucket that says how to run it. There are none when the minutes buy none."""
    if minutes <= 0:
        return []
    resolved_branch = branch or os.environ.get("HEAD_REF") or os.environ.get("GITHUB_HEAD_REF") or None
    mode = os.environ.get("CI_PR_FIRST_STAGE_MODE", "").strip().lower()
    env_shard_seconds = _env_canary_seconds()
    if canary_seconds is not None or mode == "canary" or env_shard_seconds is not None or minutes <= CANARY_MAX_MINUTES:
        shard_cap = _clamp_canary_seconds(canary_seconds if canary_seconds is not None else env_shard_seconds)
        max_shards = max(1, min(CANARY_MAX_SHARDS, int(math.floor(minutes))))
        return plan_canary(
            selection, changed, edited, failed_before, repository, history, words, cores,
            max_seconds=shard_cap, max_shards=max_shards, now=now, branch=resolved_branch,
        )
    shards = minutes * 60 / (START_SECONDS + SECONDS_PER_PLANNED * SHARD_SECONDS)
    if not round(shards):
        return []
    failed_weights = read_failed_weights(failed_before, now=now, branch=resolved_branch, changed=changed)
    chosen = choose(selection, changed, edited, failed_weights, repository, history, words, shards * SHARD_SECONDS * cores)
    return _pack_stage_shards(chosen, repository, history, cores, SHARD_SECONDS, round(shards), split_files=True)


def main(argv=None):
    """CLI entrypoint for fetching/updating the 24h shared failure ledger safely from CI workflows."""
    parser = argparse.ArgumentParser(description="Manage the 24h shared failure ledger for Tier 0 Canary selection.")
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch-ledger", help="Fetch and merge recent main + PR failures into a 24h JSON ledger.")
    fetch.add_argument("--output", type=Path, required=True, help="Path to write shared-failure-ledger.json.")
    fetch.add_argument("--existing", type=Path, help="Existing ledger JSON to merge and prune (defaults to --output).")
    fetch.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""), help="GitHub repository (owner/name).")
    fetch.add_argument("--workflow", default="ci.yml", help="Workflow filename or ID.")
    fetch.add_argument("--main-branch", default="main", help="Primary branch name for main failure tracking.")
    fetch.add_argument("--head-ref", default=os.environ.get("HEAD_REF") or os.environ.get("GITHUB_HEAD_REF") or "")
    fetch.add_argument("--head-repo-id", default=os.environ.get("HEAD_REPOSITORY", ""))
    fetch.add_argument("--base-repo-id", default=os.environ.get("BASE_REPOSITORY", ""))
    fetch.add_argument("--is-fork", action="store_true", help="Explicitly mark the current PR as a fork.")
    fetch.add_argument("--max-age-hours", type=float, default=LEDGER_TTL_SECONDS / 3600.0)
    fetch.add_argument("--max-main-runs", type=int, default=MAX_MAIN_RUNS)
    fetch.add_argument("--max-pr-runs", type=int, default=MAX_PR_RUNS)
    fetch.add_argument("--max-api-calls", type=int, default=MAX_API_CALLS)
    fetch.add_argument("--timeout", type=float, default=API_TIMEOUT_SECONDS)
    options = parser.parse_args(argv)

    if options.command == "fetch-ledger":
        existing = options.existing or options.output
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        ledger = fetch_shared_ledger(
            options.repo, token=token, workflow=options.workflow, main_branch=options.main_branch,
            head_ref=options.head_ref or None, head_repository_id=options.head_repo_id or None,
            base_repository_id=options.base_repo_id or None, is_fork=options.is_fork,
            event_path=os.environ.get("GITHUB_EVENT_PATH"), existing=existing if existing.is_file() else None,
            max_age_seconds=max(60.0, options.max_age_hours * 3600.0), max_main_runs=max(0, options.max_main_runs),
            max_pr_runs=max(0, options.max_pr_runs), max_api_calls=max(1, options.max_api_calls),
            timeout_seconds=max(1.0, options.timeout),
        )
        write_ledger(options.output, ledger)
        meta = ledger["meta"]
        print(f"Shared failure ledger: {len(ledger['runs'])} runs "
              f"(fetched={meta['fetched_runs']}, api_calls={meta['api_calls']}, "
              f"degraded={meta['degraded_reason'] or 'none'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
