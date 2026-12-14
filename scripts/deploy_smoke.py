#!/usr/bin/env python3
"""Public-safe post-deploy synthetic smoke and auto-rollback gate CLI.

Probes the application's unauthenticated health endpoints (/health/live,
/health/ready, /health/service) across configurable sample rounds, verifies
HTTP 200 status, expected JSON health payloads, optional build commit match,
error-rate ceiling, and p95 latency ceiling, then emits a deterministic JSON
summary for automated rollback decisions.

Exit codes:
  0  Smoke check passed (rollback_required: false)
  1  Smoke check failed (rollback_required: true)
  2  Invalid CLI arguments
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

HEALTH_PATHS: tuple[str, ...] = (
    "/health/live",
    "/health/ready",
    "/health/service",
)
COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
MIN_OBSERVED_COMMIT_LEN = 7


class _NoRedirectHandler(urllib_request.HTTPRedirectHandler):
    """Fail closed on 3xx redirects rather than silently following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_opener() -> urllib_request.OpenerDirector:
    return urllib_request.build_opener(_NoRedirectHandler())


def validate_base_url(base_url: str) -> str:
    raw = (base_url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError("base-url must be a non-empty http or https URL without whitespace")
    parsed = urllib_parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme {parsed.scheme!r}; only http and https are allowed")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("base-url must include a host")
    if parsed.query or parsed.fragment:
        raise ValueError("base-url must not include query parameters or fragments")
    return raw.rstrip("/")


def normalize_expected_commit(commit: str | None) -> str | None:
    if commit is None:
        return None
    cleaned = commit.strip()
    if not COMMIT_RE.match(cleaned):
        raise ValueError("expected-commit must be 7 to 40 hexadecimal characters")
    return cleaned.lower()


def extract_commit_from_live(payload: dict[str, Any]) -> str | None:
    direct = payload.get("commit")
    if isinstance(direct, str) and direct.strip():
        return direct.strip().lower()
    release = payload.get("release")
    if isinstance(release, str) and "+" in release:
        metadata = release.split("+", 1)[1].strip().lower()
        if metadata:
            return metadata
    return None


def commit_matches(observed: str | None, expected: str) -> bool:
    if not observed:
        return False
    obs = observed.strip().lower()
    exp = expected.strip().lower()
    if not re.fullmatch(r"[0-9a-f]+", obs):
        return False
    if len(exp) >= len(obs):
        return len(obs) >= MIN_OBSERVED_COMMIT_LEN and exp.startswith(obs)
    return obs.startswith(exp)


def validate_health_payload(path: str, payload: Any) -> tuple[bool, str | None, str | None]:
    """Validate response JSON against apps/api/main.py health endpoint contracts.

    Returns (is_valid, error_message, observed_commit_or_none).
    """
    if not isinstance(payload, dict):
        return False, "response JSON must be an object", None
    status = payload.get("status")
    if path == "/health/live":
        if status != "alive":
            return False, f"expected status 'alive', got {status!r}", None
        version = payload.get("version")
        if not isinstance(version, str) or not version.strip():
            return False, "missing non-empty 'version' field", None
        release = payload.get("release")
        if not isinstance(release, str) or not release.strip():
            return False, "missing non-empty 'release' field", None
        return True, None, extract_commit_from_live(payload)
    if path in ("/health/ready", "/health/service"):
        if status != "ready":
            return False, f"expected status 'ready', got {status!r}", None
        return True, None, None
    return False, f"unexpected health path {path!r}", None


def percentile_ms(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[index], 2)


def probe_once(
    opener: urllib_request.OpenerDirector,
    base_url: str,
    path: str,
    timeout_seconds: float,
) -> tuple[bool, int | None, float, str | None, str | None]:
    """Execute one HTTP GET against a health endpoint.

    Returns (ok, status_code, latency_ms, error_message, observed_commit).
    """
    url = f"{base_url}{path}"
    req = urllib_request.Request(
        url,
        method="GET",
        headers={
            "Accept": "application/json",
            "Cache-Control": "no-store",
            "User-Agent": "shiftez-deploy-smoke/1",
        },
    )
    started = time.perf_counter()
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:
            status_code = int(resp.getcode())
            raw_body = resp.read()
    except urllib_error.HTTPError as exc:
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return False, int(exc.code), elapsed_ms, f"HTTP {exc.code}", None
    except (urllib_error.URLError, TimeoutError, OSError) as exc:
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        reason = getattr(exc, "reason", exc)
        return False, None, elapsed_ms, f"request error: {reason}", None

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    if status_code != 200:
        return False, status_code, elapsed_ms, f"expected HTTP 200, got {status_code}", None

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, status_code, elapsed_ms, f"invalid JSON: {exc}", None

    valid, validation_error, observed_commit = validate_health_payload(path, payload)
    if not valid:
        return False, status_code, elapsed_ms, validation_error, observed_commit
    return True, status_code, elapsed_ms, None, observed_commit


def run_smoke(
    *,
    base_url: str,
    expected_commit: str | None = None,
    samples: int = 5,
    timeout_seconds: float = 5.0,
    max_error_rate: float = 0.0,
    max_p95_ms: float = 1500.0,
    retry_attempts: int = 1,
) -> dict[str, Any]:
    opener = _build_opener()
    probes: list[dict[str, Any]] = []
    latencies: list[float] = []
    observed_commits: list[str] = []

    for round_index in range(1, samples + 1):
        for path in HEALTH_PATHS:
            ok = False
            status_code: int | None = None
            latency_ms = 0.0
            err: str | None = None
            observed_commit: str | None = None
            attempts_used = 0

            for attempt in range(1, retry_attempts + 1):
                attempts_used = attempt
                ok, status_code, latency_ms, err, observed_commit = probe_once(
                    opener, base_url, path, timeout_seconds
                )
                if ok:
                    break

            latencies.append(latency_ms)
            if path == "/health/live" and ok and observed_commit:
                observed_commits.append(observed_commit)

            probes.append(
                {
                    "round": round_index,
                    "path": path,
                    "ok": ok,
                    "status_code": status_code,
                    "latency_ms": latency_ms,
                    "attempts": attempts_used,
                    "error": err,
                }
            )

    total_probes = len(probes)
    failed_probes = sum(1 for probe in probes if not probe["ok"])
    error_rate = round(failed_probes / total_probes, 6) if total_probes else 1.0
    p95_ms = percentile_ms(latencies, 95.0)

    unique_commits = list(dict.fromkeys(observed_commits))
    primary_commit = unique_commits[0] if len(unique_commits) == 1 else (unique_commits[0] if unique_commits else None)

    failures: list[str] = []
    if error_rate > max_error_rate:
        failures.append(
            f"error_rate {error_rate:.6f} exceeded max_error_rate {max_error_rate:.6f} "
            f"({failed_probes}/{total_probes} probes failed)"
        )
    if p95_ms > max_p95_ms:
        failures.append(f"p95_ms {p95_ms:.2f} exceeded max_p95_ms {max_p95_ms:.2f}")

    if len(unique_commits) > 1:
        failures.append(f"inconsistent commits observed across /health/live samples: {unique_commits}")

    if expected_commit is not None:
        if not unique_commits:
            failures.append(f"expected_commit {expected_commit} could not be verified: no commit observed on /health/live")
        else:
            mismatched = [c for c in unique_commits if not commit_matches(c, expected_commit)]
            if mismatched:
                failures.append(
                    f"observed_commit {mismatched[0]} did not match expected_commit {expected_commit}"
                )

    ok_overall = len(failures) == 0
    return {
        "ok": ok_overall,
        "rollback_required": not ok_overall,
        "base_url": base_url,
        "samples": samples,
        "expected_commit": expected_commit,
        "observed_commit": primary_commit,
        "error_rate": error_rate,
        "p95_ms": p95_ms,
        "max_error_rate": max_error_rate,
        "max_p95_ms": max_p95_ms,
        "probes": probes,
        "failures": failures,
    }


def _emit_summary(summary: dict[str, Any], json_out: str | None) -> None:
    encoded = json.dumps(summary, indent=2, sort_keys=False) + "\n"
    sys.stdout.write(encoded)
    sys.stdout.flush()
    if json_out:
        out_path = Path(json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded, encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Post-deploy synthetic smoke probe for /health/live, /health/ready, and /health/service."
    )
    parser.add_argument("--base-url", required=True, help="Target http(s) base URL to probe.")
    parser.add_argument(
        "--expected-commit",
        default=None,
        help="Optional expected ROTA_BUILD_COMMIT (7-40 hex chars).",
    )
    parser.add_argument("--samples", type=int, default=5, help="Number of probe rounds (default: 5).")
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=5.0,
        help="Per-request timeout in seconds (default: 5.0).",
    )
    parser.add_argument(
        "--max-error-rate",
        type=float,
        default=0.0,
        help="Maximum allowed probe error fraction in [0.0, 1.0] (default: 0.0).",
    )
    parser.add_argument(
        "--max-p95-ms",
        type=float,
        default=1500.0,
        help="Maximum allowed p95 latency in milliseconds (default: 1500.0).",
    )
    parser.add_argument(
        "--retry-attempts",
        type=int,
        default=1,
        help="Attempts per endpoint probe before recording failure (default: 1).",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Optional path to write the structured JSON summary.",
    )
    return parser


def _validate_args(args: argparse.Namespace) -> tuple[str, str | None]:
    base_url = validate_base_url(args.base_url)
    expected_commit = normalize_expected_commit(args.expected_commit)
    if args.samples < 1:
        raise ValueError("--samples must be >= 1")
    if not math.isfinite(args.timeout_seconds) or args.timeout_seconds <= 0:
        raise ValueError("--timeout-seconds must be a finite number > 0")
    if not math.isfinite(args.max_error_rate) or not (0.0 <= args.max_error_rate <= 1.0):
        raise ValueError("--max-error-rate must be between 0.0 and 1.0")
    if not math.isfinite(args.max_p95_ms) or args.max_p95_ms <= 0:
        raise ValueError("--max-p95-ms must be a finite number > 0")
    if args.retry_attempts < 1:
        raise ValueError("--retry-attempts must be >= 1")
    return base_url, expected_commit


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        base_url, expected_commit = _validate_args(args)
    except ValueError as exc:
        summary = {
            "ok": False,
            "rollback_required": False,
            "base_url": args.base_url,
            "samples": args.samples,
            "expected_commit": args.expected_commit,
            "observed_commit": None,
            "error_rate": 0.0,
            "p95_ms": 0.0,
            "max_error_rate": args.max_error_rate,
            "max_p95_ms": args.max_p95_ms,
            "probes": [],
            "failures": [f"invalid argument: {exc}"],
        }
        _emit_summary(summary, args.json_out)
        return 2

    summary = run_smoke(
        base_url=base_url,
        expected_commit=expected_commit,
        samples=args.samples,
        timeout_seconds=args.timeout_seconds,
        max_error_rate=args.max_error_rate,
        max_p95_ms=args.max_p95_ms,
        retry_attempts=args.retry_attempts,
    )
    _emit_summary(summary, args.json_out)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
