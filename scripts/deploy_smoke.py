#!/usr/bin/env python3
"""Public-safe post-deploy synthetic smoke and auto-rollback gate CLI.

Probes the application's unauthenticated health endpoints (/health/live,
/health/ready, /health/service) across configurable sample rounds, verifies
HTTP 200 status, expected JSON health payloads, exact build commit match,
error-rate ceiling, and p95 latency ceiling, then emits a deterministic JSON
summary for automated rollback decisions.

Exit codes:
  0  Smoke check passed (rollback_required: false)
  1  Smoke check failed (rollback_required: true)
  2  Invalid CLI arguments
"""
from __future__ import annotations

import argparse
import http.client
import json
import math
from pathlib import Path
import re
import sys
import tempfile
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
COMMIT_RE = re.compile(r"[0-9a-fA-F]{40}")


class _NoRedirectHandler(urllib_request.HTTPRedirectHandler):
    """Fail closed on 3xx redirects rather than silently following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_opener() -> urllib_request.OpenerDirector:
    return urllib_request.build_opener(urllib_request.ProxyHandler({}), _NoRedirectHandler())


def validate_base_url(raw: str) -> str:
    if not raw or not raw.isprintable() or any(ch.isspace() for ch in raw):
        raise ValueError("base-url must be a non-empty http or https URL without whitespace")
    parsed = urllib_parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme {parsed.scheme!r}; only http and https are allowed")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("base-url must include a host")
    if parsed.username is not None or parsed.port == 0 or parsed.netloc.endswith(":"):
        raise ValueError("base-url must not include credentials or an invalid port")
    if "?" in raw or "#" in raw:
        raise ValueError("base-url must not include query parameters or fragments")
    return raw.rstrip("/")


def normalize_expected_commit(commit: str) -> str:
    if not COMMIT_RE.fullmatch(commit):
        raise ValueError("expected-commit must be exactly 40 hexadecimal characters")
    return commit.lower()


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
        prefix, _, commit = release.partition("+")
        if prefix != version or not COMMIT_RE.fullmatch(commit):
            return False, "no commit observed in a full version+SHA release", None
        direct = payload.get("commit", commit)
        if not isinstance(direct, str) or direct.lower() != commit.lower():
            return False, "commit disagrees with release", None
        return True, None, commit.lower()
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
    except (OSError, http.client.HTTPException, ValueError, OverflowError) as exc:
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        reason = getattr(exc, "reason", exc)
        return False, None, elapsed_ms, f"request error: {reason}", None

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    if status_code != 200:
        return False, status_code, elapsed_ms, f"expected HTTP 200, got {status_code}", None

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        return False, status_code, elapsed_ms, f"invalid JSON: {exc}", None

    valid, validation_error, observed_commit = validate_health_payload(path, payload)
    if not valid:
        return False, status_code, elapsed_ms, validation_error, observed_commit
    return True, status_code, elapsed_ms, None, observed_commit


def run_smoke(
    *,
    base_url: str,
    expected_commit: str,
    samples: int = 5,
    timeout_seconds: float = 5.0,
    max_error_rate: float = 0.0,
    max_p95_ms: float = 1500.0,
    retry_attempts: int = 1,
) -> dict[str, Any]:
    opener = _build_opener()
    failures: list[str] = []
    probes: list[dict[str, Any]] = []
    latencies: list[float] = []
    observed_commits: list[str] = []

    for round_index in range(1, samples + 1):
        for path in HEALTH_PATHS:
            # A later response cannot undo a failed readiness or identity check during drain.
            attempts = retry_attempts if path == "/health/service" else 1
            for attempt in range(1, attempts + 1):
                ok, status_code, latency_ms, err, observed_commit = probe_once(
                    opener, base_url, path, timeout_seconds
                )
                if ok:
                    break

            latencies.append(latency_ms)
            if path == "/health/live" and ok:
                if observed_commit is not None:
                    observed_commits.append(observed_commit)
                if observed_commit != expected_commit:
                    ok = False
                    err = f"observed_commit {observed_commit} did not match expected_commit {expected_commit}"
            if not ok and path in ("/health/live", "/health/ready"):
                failures.append(f"round {round_index} {path}: {err}")

            probes.append(
                {
                    "round": round_index,
                    "path": path,
                    "ok": ok,
                    "status_code": status_code,
                    "latency_ms": latency_ms,
                    "attempts": attempt,
                    "error": err,
                }
            )

    total_probes = len(probes)
    failed_probes = sum(1 for probe in probes if not probe["ok"])
    error_rate = failed_probes / total_probes if total_probes else 1.0
    p95_ms = percentile_ms(latencies, 95.0)

    unique_commits = list(dict.fromkeys(observed_commits))
    complete_identity = len(unique_commits) == 1 and len(observed_commits) == samples

    if error_rate > max_error_rate:
        failures.append(
            f"error_rate {error_rate:.6f} exceeded max_error_rate {max_error_rate:.6f} "
            f"({failed_probes}/{total_probes} probes failed)"
        )
    if p95_ms > max_p95_ms:
        failures.append(f"p95_ms {p95_ms:.2f} exceeded max_p95_ms {max_p95_ms:.2f}")

    if len(unique_commits) > 1:
        failures.append(f"inconsistent commits observed across /health/live samples: {unique_commits}")

    ok_overall = complete_identity and not failures
    return {
        "ok": ok_overall,
        "rollback_required": not ok_overall,
        "base_url": base_url,
        "samples": samples,
        "expected_commit": expected_commit,
        "observed_commit": unique_commits[0] if complete_identity else None,
        "error_rate": round(error_rate, 6),
        "p95_ms": p95_ms,
        "max_error_rate": max_error_rate,
        "max_p95_ms": max_p95_ms,
        "probes": probes,
        "failures": failures,
    }


def _write_summary_file(out_path: Path, encoded: str) -> None:
    # Never expose a partially written decision or announce success before publication.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=out_path.parent,
                                     delete_on_close=False) as output:
        output.write(encoded)
        output.close()
        Path(output.name).replace(out_path)


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def build_parser(*, output_only: bool = False) -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        add_help=False,
        allow_abbrev=False,
        description="Post-deploy synthetic smoke probe for /health/live, /health/ready, and /health/service."
    )
    parser.add_argument("--json-out", help="Optional path to write the structured JSON summary.")
    if output_only:
        return parser
    parser.add_argument("--base-url", required=True, help="Target http(s) base URL to probe.")
    parser.add_argument(
        "--expected-commit",
        required=True,
        help="Expected ROTA_BUILD_COMMIT (40 hex chars).",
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
        help="Attempts per /health/service probe before recording failure (default: 1).",
    )
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Validate controller inputs without starting network probes."""
    if argv is None:
        argv = sys.argv[1:]
    # Invalidate the previous decision even if parsing another option fails.
    output, _ = build_parser(output_only=True).parse_known_args(argv)
    if output.json_out is not None:
        target = Path(output.json_out)
        if not output.json_out.strip() or target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError("--json-out must name a regular file")
        target.unlink(missing_ok=True)

    parser = build_parser()
    if "-h" in argv or "--help" in argv:
        # argparse's default help action exits 0 without making a decision.
        parser.print_help(sys.stderr)
        raise ValueError("help requested without a smoke decision")
    args = parser.parse_args(argv)
    args.base_url = validate_base_url(args.base_url)
    args.expected_commit = normalize_expected_commit(args.expected_commit)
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
    if args.json_out is not None:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(argv)
    except (ValueError, OSError) as exc:
        print(json.dumps({
            "ok": False,
            "rollback_required": False,
            "probes": [],
            "failures": [f"invalid argument: {exc}"],
        }))
        return 2

    options = vars(args)
    json_out = options.pop("json_out")
    summary = run_smoke(**options)
    encoded = json.dumps(summary, indent=2, allow_nan=False) + "\n"
    if json_out:
        try:
            _write_summary_file(Path(json_out), encoded)
        except OSError as exc:
            summary.update(ok=False, rollback_required=True)
            summary["failures"].append(f"summary output failed: {exc}")
            encoded = json.dumps(summary) + "\n"
    delivered = False
    try:
        if sys.stdout.write(encoded) != len(encoded):
            raise OSError("incomplete summary output")
        sys.stdout.flush()
        delivered = True
    except OSError as exc:
        print(json.dumps({"ok": False, "rollback_required": True, "failures": [str(exc)]}), file=sys.stderr)
        return 1
    finally:
        if json_out and summary["ok"] and not delivered:
            Path(json_out).unlink(missing_ok=True)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
