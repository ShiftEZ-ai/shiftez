#!/usr/bin/env python3
"""Immutable LKGR pointer helper and guarded red-main revert/roll-forward engine.

Subcommands:
  - ``lkgr-check``: Validate an LKGR JSON record against the strict schema and
    immutable ``sha256:`` digest format.
  - ``lkgr-advance``: Advance the LKGR pointer only on green ``main`` commits;
    freeze fail-closed on red ``main``, non-``main`` branches, or invalid digests.
    When ``deployable_changed=false``, advances ``commit_sha`` while preserving
    the existing verified ``image_ref`` and ``digest``.
  - ``red-main-action``: Decide (and optionally prepare a local revert branch)
    after a failed ``main`` CI run:
      1. Flake filter: single targeted retry of only the failed nodeids.
         Only explicit non-empty failed nodeids with ``retry_exit_code == 1``
         constitute a confirmed test-retry failure.
      2. Migration safety guard (Invariant #3): always inspects git via
         NUL-delimited ``git diff-tree -z``, unions with any caller-supplied
         paths, and fails closed to ``open_rollforward_issue`` whenever any
         migration file is touched, the path set is empty, or git inspection
         fails.
      3. Current main: a newer green ``main`` run, or failed tests that pass on
         current ``main``, open nothing.
      4. One culprit: a revert needs exactly one commit since the last green
         ``main`` run, and that commit must be able to cause the failure.
         Otherwise an alert lists every candidate commit.
      5. Guarded Revert PR: non-migration confirmed failures open an idempotent
         PR on ``revert/auto-<short_sha>`` targeting ``main`` — NEVER pushing
         directly to ``main``. On revert conflict, aborts cleanly, restores the
         original ref, deletes the partial revert branch, and falls back to
         ``action=open_rollforward_issue`` in both JSON and ``$GITHUB_OUTPUT``.
  - ``green-main-cleanup``: After a green ``main`` run, list the older alerts that
    name no failed test, for the workflow to close.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from tempfile import NamedTemporaryFile
from threading import Timer
from typing import Any

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
IMAGE_REF_RE = re.compile(
    r"^[a-z0-9][a-z0-9._-]*(?::[0-9]+)?(?:/[a-z0-9._-]+)*@sha256:[0-9a-f]{64}$"
)

LKGR_FIELDS: frozenset[str] = frozenset({
    "commit_sha",
    "image_ref",
    "digest",
    "workflow_run_id",
    "updated_at",
    "previous_image_ref",
    "previous_digest",
})

MIGRATION_VERSIONS_PREFIX = "migrations/versions/"
MIGRATION_SAFETY_FILE = "migrations/safety_declarations.json"

REVERT_BRANCH_PREFIX = "revert/auto-"
ROLLFORWARD_TITLE_PREFIX = "[Roll-Forward Alert] Red main on "
ROLLFORWARD_MARKER_RE = re.compile(r"<!-- shiftez-rollforward:([0-9a-f]{40}) -->")
CONFIRMED_TESTS_HEADING = "### Failed test nodeids (confirmed on retry)"
REPORTED_TESTS_HEADING = "### Reported failed test nodeids"
NO_NAMED_TESTS_BULLET = "- _(no individual pytest nodeids reported)_"
MAX_HISTORY_COMMITS = 200
MAX_LISTED_CANDIDATES = 50  # GitHub limits the length of an issue
# Several times what the repository needs. Beyond any of them the guard opens an alert instead of a revert.
MAX_TEST_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_TEST_FILE_BYTES = 2 * 1024 * 1024
MAX_TEST_FILES_READ = 1500
TEST_ARCHIVE_SECONDS = 60
PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "master"})

# Strictly repository-verified labels only.
ROLLFORWARD_LABELS: tuple[str, ...] = ("kind:bug",)
REVERT_PR_LABELS: tuple[str, ...] = ("kind:bug",)


class GitInspectionError(RuntimeError):
    """Raised when git commit inspection fails."""


class MigrationRevertBlockedError(RuntimeError):
    """Raised when automated revert is blocked by the append-only migration invariant."""


class IdempotencyCheckError(RuntimeError):
    """Raised when open PR/issue idempotency payloads are missing, blank, or malformed."""


def _single_line(text: str) -> str:
    return " ".join(text.replace("\r", " ").replace("\n", " ").split())


def normalize_repo_path(path: str, *, from_git: bool = False) -> str:
    """Normalize a repository-relative path without stripping quotes or rewriting backslashes.

    Paths read from ``git -z`` are already exact repo-relative POSIX paths and
    are returned verbatim.
    """
    if from_git:
        return path
    if not path.strip():
        return ""
    cleaned = path.strip("\r\n")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def validate_digest(value: object) -> bool:
    return type(value) is str and DIGEST_RE.fullmatch(value) is not None


def validate_commit_sha(value: object) -> bool:
    return type(value) is str and COMMIT_SHA_RE.fullmatch(value) is not None


def validate_image_ref(image_ref: object, digest: object) -> bool:
    if type(image_ref) is not str or not validate_digest(digest):
        return False
    assert isinstance(digest, str)
    if IMAGE_REF_RE.fullmatch(image_ref) is None:
        return False
    return image_ref.endswith(f"@{digest}")


def validate_workflow_run_id(value: object) -> bool:
    if type(value) is int:
        return value > 0
    return type(value) is str and bool(value.strip()) and "\n" not in value and "\r" not in value


def validate_iso_timestamp(value: object) -> bool:
    if type(value) is str and value.strip():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return False
        return parsed.tzinfo is not None
    return False


def _parse_bool(raw: str) -> bool:
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes"}:
        return True
    if lowered in {"0", "false", "no"}:
        return False
    raise argparse.ArgumentTypeError(f"Expected boolean true/false, got {raw!r}")


# ---------------------------------------------------------------------------
# Immutable LKGR Pointer Schema & Operations
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LkgrRecord:
    commit_sha: str
    image_ref: str
    digest: str
    workflow_run_id: str
    updated_at: str
    previous_image_ref: str | None = None
    previous_digest: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        return {
            "commit_sha": self.commit_sha,
            "image_ref": self.image_ref,
            "digest": self.digest,
            "workflow_run_id": self.workflow_run_id,
            "updated_at": self.updated_at,
            "previous_image_ref": self.previous_image_ref,
            "previous_digest": self.previous_digest,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"


@dataclass(frozen=True, slots=True)
class LkgrCheckResult:
    valid: bool
    status: str  # "ok" | "missing" | "invalid"
    record: LkgrRecord | None = None
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "valid": self.valid,
            "status": self.status,
            "record": self.record.to_dict() if self.record is not None else None,
            "errors": list(self.errors),
        }

    def github_output_lines(self) -> list[str]:
        return [
            f"valid={'true' if self.valid else 'false'}",
            f"status={self.status}",
            f"commit_sha={self.record.commit_sha if self.record else ''}",
            f"image_ref={self.record.image_ref if self.record else ''}",
            f"digest={self.record.digest if self.record else ''}",
        ]


@dataclass(frozen=True, slots=True)
class LkgrAdvanceResult:
    status: str  # "advanced" | "frozen"
    advanced: bool
    reused_image: bool
    reason: str
    record: LkgrRecord | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "advanced": self.advanced,
            "reused_image": self.reused_image,
            "reason": self.reason,
            "record": self.record.to_dict() if self.record is not None else None,
        }

    def github_output_lines(self) -> list[str]:
        return [
            f"status={self.status}",
            f"advanced={'true' if self.advanced else 'false'}",
            f"reused_image={'true' if self.reused_image else 'false'}",
            f"reason={_single_line(self.reason)}",
            f"commit_sha={self.record.commit_sha if self.record else ''}",
            f"image_ref={self.record.image_ref if self.record else ''}",
            f"digest={self.record.digest if self.record else ''}",
        ]


def parse_lkgr_record(data: Mapping[str, Any]) -> tuple[LkgrRecord | None, list[str]]:
    """Validate and deserialize a dict into an immutable ``LkgrRecord``."""
    errors: list[str] = []
    if not isinstance(data, Mapping):
        return None, ["LKGR record must be a JSON object"]

    extra_keys = sorted(set(data.keys()) - LKGR_FIELDS)
    if extra_keys:
        errors.append(f"Unexpected LKGR fields: {', '.join(extra_keys)}")

    commit_sha = data.get("commit_sha")
    if not validate_commit_sha(commit_sha):
        errors.append("commit_sha must be a 40-character lowercase hex SHA")

    digest = data.get("digest")
    if not validate_digest(digest):
        errors.append("digest must match ^sha256:[0-9a-f]{64}$")

    image_ref = data.get("image_ref")
    if not validate_image_ref(image_ref, digest):
        errors.append("image_ref must be a digest-pinned OCI reference ending with @<digest>")

    raw_run_id = data.get("workflow_run_id")
    if not validate_workflow_run_id(raw_run_id):
        errors.append("workflow_run_id must be a non-empty string or positive integer")
    workflow_run_id = str(raw_run_id).strip() if validate_workflow_run_id(raw_run_id) else ""

    updated_at = data.get("updated_at")
    if not validate_iso_timestamp(updated_at):
        errors.append("updated_at must be a timezone-aware ISO-8601 timestamp")

    prev_ref = data.get("previous_image_ref")
    prev_digest = data.get("previous_digest")
    if prev_ref == "":
        prev_ref = None
    if prev_digest == "":
        prev_digest = None

    if (prev_ref is None) != (prev_digest is None):
        errors.append("previous_image_ref and previous_digest must either both be set or both be null")
    elif prev_ref is not None and prev_digest is not None:
        if not validate_digest(prev_digest):
            errors.append("previous_digest must match ^sha256:[0-9a-f]{64}$")
        elif not validate_image_ref(prev_ref, prev_digest):
            errors.append("previous_image_ref must be a digest-pinned OCI reference ending with @<previous_digest>")

    if errors:
        return None, errors

    return (
        LkgrRecord(
            commit_sha=commit_sha,
            image_ref=image_ref,
            digest=digest,
            workflow_run_id=workflow_run_id,
            updated_at=updated_at,
            previous_image_ref=prev_ref,
            previous_digest=prev_digest,
        ),
        [],
    )


def check_lkgr_record(raw: LkgrRecord | Mapping[str, Any] | str | None) -> LkgrCheckResult:
    """Validate an LKGR record supplied as a JSON string, mapping, or LkgrRecord."""
    if raw is None:
        return LkgrCheckResult(valid=False, status="missing", errors=("LKGR record is missing",))
    if isinstance(raw, LkgrRecord):
        record, errors = parse_lkgr_record(raw.to_dict())
        return LkgrCheckResult(valid=not errors, status="ok" if not errors else "invalid", record=record, errors=tuple(errors))
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return LkgrCheckResult(valid=False, status="missing", errors=("LKGR record is empty",))
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError as exc:
            return LkgrCheckResult(valid=False, status="invalid", errors=(f"Invalid JSON: {exc.msg}",))
        data = decoded
    else:
        data = raw

    record, errors = parse_lkgr_record(data)
    if errors:
        return LkgrCheckResult(valid=False, status="invalid", record=None, errors=tuple(errors))
    return LkgrCheckResult(valid=True, status="ok", record=record, errors=())


def advance_lkgr(
    *,
    ci_conclusion: str,
    branch: str,
    commit_sha: str,
    workflow_run_id: str | int,
    deployable_changed: bool,
    current_record: LkgrRecord | Mapping[str, Any] | str | None = None,
    image_ref: str | None = None,
    digest: str | None = None,
    updated_at: str | None = None,
) -> LkgrAdvanceResult:
    """Advance LKGR on green ``main``; freeze fail-closed on red ``main`` or invalid inputs."""
    existing: LkgrRecord | None = None
    if current_record is not None:
        checked = check_lkgr_record(current_record)
        if checked.valid:
            existing = checked.record
        elif checked.status == "invalid":
            return LkgrAdvanceResult(
                status="frozen",
                advanced=False,
                reused_image=False,
                reason=f"invalid_current_lkgr: {'; '.join(checked.errors)}",
                record=None,
            )

    # Hard fail-closed gate: only green main may advance LKGR.
    if branch != "main":
        return LkgrAdvanceResult(
            status="frozen",
            advanced=False,
            reused_image=False,
            reason=f"non_main_branch:{branch or 'empty'}",
            record=existing,
        )
    if ci_conclusion != "success":
        return LkgrAdvanceResult(
            status="frozen",
            advanced=False,
            reused_image=False,
            reason=f"red_main_ci_conclusion:{ci_conclusion or 'unknown'}",
            record=existing,
        )

    if not validate_commit_sha(commit_sha):
        return LkgrAdvanceResult(
            status="frozen",
            advanced=False,
            reused_image=False,
            reason="invalid_commit_sha",
            record=existing,
        )

    if not validate_workflow_run_id(workflow_run_id):
        return LkgrAdvanceResult(
            status="frozen",
            advanced=False,
            reused_image=False,
            reason="invalid_workflow_run_id",
            record=existing,
        )
    normalized_run_id = str(workflow_run_id).strip()

    timestamp = updated_at if updated_at is not None else utc_now_iso()
    if not validate_iso_timestamp(timestamp):
        return LkgrAdvanceResult(
            status="frozen",
            advanced=False,
            reused_image=False,
            reason="invalid_updated_at",
            record=existing,
        )

    if not deployable_changed:
        if existing is None:
            return LkgrAdvanceResult(
                status="frozen",
                advanced=False,
                reused_image=False,
                reason="no_existing_lkgr_for_image_reuse",
                record=None,
            )
        reused = LkgrRecord(
            commit_sha=commit_sha,
            image_ref=existing.image_ref,
            digest=existing.digest,
            workflow_run_id=normalized_run_id,
            updated_at=timestamp,
            previous_image_ref=existing.previous_image_ref,
            previous_digest=existing.previous_digest,
        )
        return LkgrAdvanceResult(
            status="advanced",
            advanced=True,
            reused_image=True,
            reason="green_main_reuse_verified_image",
            record=reused,
        )

    if not validate_digest(digest):
        return LkgrAdvanceResult(
            status="frozen",
            advanced=False,
            reused_image=False,
            reason="invalid_digest",
            record=existing,
        )
    if not validate_image_ref(image_ref, digest):
        return LkgrAdvanceResult(
            status="frozen",
            advanced=False,
            reused_image=False,
            reason="invalid_image_ref",
            record=existing,
        )
    assert isinstance(digest, str) and isinstance(image_ref, str)

    if existing is not None:
        if existing.digest != digest:
            prev_ref: str | None = existing.image_ref
            prev_digest: str | None = existing.digest
        else:
            prev_ref = existing.previous_image_ref
            prev_digest = existing.previous_digest
    else:
        prev_ref = None
        prev_digest = None

    updated = LkgrRecord(
        commit_sha=commit_sha,
        image_ref=image_ref,
        digest=digest,
        workflow_run_id=normalized_run_id,
        updated_at=timestamp,
        previous_image_ref=prev_ref,
        previous_digest=prev_digest,
    )
    return LkgrAdvanceResult(
        status="advanced",
        advanced=True,
        reused_image=False,
        reason="green_main_new_image",
        record=updated,
    )


def write_lkgr_record_atomic(record: LkgrRecord, output_path: Path | str) -> None:
    """Atomically write an LKGR JSON record to ``output_path``."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, delete=False) as tmp:
        tmp.write(record.to_json())
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, target)


# ---------------------------------------------------------------------------
# Guarded Red-Main Decision Engine & Revert / Roll-Forward Helpers
# ---------------------------------------------------------------------------


def is_migration_safety_path(path: str, *, from_git: bool = False) -> bool:
    """Return True when ``path`` is protected by the append-only migration invariant."""
    normalized = normalize_repo_path(path, from_git=from_git)
    return normalized.startswith(MIGRATION_VERSIONS_PREFIX) or normalized == MIGRATION_SAFETY_FILE


def find_migration_files(paths: Iterable[str], *, from_git: bool = False) -> tuple[str, ...]:
    """Return sorted unique migration-safety paths found in ``paths``."""
    return tuple(
        sorted({
            normalized
            for raw in paths
            if (normalized := normalize_repo_path(raw, from_git=from_git))
            and is_migration_safety_path(normalized, from_git=from_git)
        })
    )


def parse_git_nul_paths(stdout: bytes) -> tuple[str, ...]:
    """Split NUL-delimited ``git diff-tree -z`` stdout into exact POSIX paths."""
    return tuple(
        sorted({
            raw.decode("utf-8", errors="replace")
            for raw in stdout.split(b"\0")
            if raw
        })
    )


def get_commit_changed_files(commit_sha: str, *, cwd: Path | str = ".") -> tuple[str, ...]:
    """Return sorted unique paths touched by ``commit_sha`` using NUL-delimited ``git diff-tree -z``."""
    if not validate_commit_sha(commit_sha):
        raise GitInspectionError(f"Invalid commit SHA: {commit_sha!r}")
    try:
        proc = subprocess.run(
            [
                "git",
                "diff-tree",
                "-z",
                "--root",
                "--no-commit-id",
                "--name-only",
                "-r",
                "-m",
                commit_sha,
            ],
            cwd=cwd,
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitInspectionError(f"Failed to invoke git diff-tree: {exc}") from exc

    if proc.returncode != 0:
        stderr_text = proc.stderr.decode("utf-8", errors="replace")
        detail = _single_line(stderr_text) or f"exit {proc.returncode}"
        raise GitInspectionError(f"git diff-tree failed for {commit_sha}: {detail}")

    return parse_git_nul_paths(proc.stdout)


def build_retry_pytest_command(
    failed_nodeids: Sequence[str],
    *,
    python_executable: str = sys.executable,
) -> list[str]:
    """Build a single-retry pytest command targeting ONLY the failed nodeids."""
    cleaned = _clean_nodeids(failed_nodeids)
    if not cleaned:
        raise ValueError("Cannot build retry command without at least one failed test nodeid")
    for nodeid in cleaned:
        if nodeid.startswith("-"):
            raise ValueError(f"Unsafe pytest nodeid starting with '-': {nodeid!r}")
    return [python_executable, "-m", "pytest", *cleaned]


def _clean_nodeids(failed_nodeids: Sequence[str]) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for raw in failed_nodeids:
        item = raw.strip()
        if item:
            seen[item] = None
    return tuple(seen.keys())


def parse_existing_github_items(
    raw: Sequence[Mapping[str, Any]] | str | None,
    *,
    kind: str,
) -> tuple[Mapping[str, Any], ...]:
    """Strictly parse open PR/issue idempotency records; fail closed on blank or malformed data."""
    if raw is None:
        raise IdempotencyCheckError(f"Missing {kind} idempotency JSON payload")
    if isinstance(raw, str):
        if not raw.strip():
            raise IdempotencyCheckError(f"Blank {kind} idempotency JSON payload")
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise IdempotencyCheckError(f"Invalid {kind} idempotency JSON: {exc.msg}") from exc
        if not isinstance(decoded, list):
            raise IdempotencyCheckError(f"Expected JSON array for {kind} idempotency payload")
        if any(not isinstance(item, Mapping) for item in decoded):
            raise IdempotencyCheckError(f"Every {kind} idempotency entry must be a JSON object")
        return tuple(decoded)
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        if any(not isinstance(item, Mapping) for item in raw):
            raise IdempotencyCheckError(f"Every {kind} idempotency entry must be a mapping")
        return tuple(raw)
    raise IdempotencyCheckError(f"Unsupported {kind} idempotency payload type: {type(raw).__name__}")


def revert_branch_name(commit_sha: str) -> str:
    if not validate_commit_sha(commit_sha):
        raise ValueError(f"Expected 40-char commit SHA, got {commit_sha!r}")
    return f"{REVERT_BRANCH_PREFIX}{commit_sha[:12]}"


def rollforward_issue_marker(commit_sha: str) -> str:
    return f"<!-- shiftez-rollforward:{commit_sha} -->"


def revert_pr_marker(commit_sha: str) -> str:
    return f"<!-- shiftez-auto-revert:{commit_sha} -->"


def find_duplicate_revert_pr(
    commit_sha: str,
    open_prs: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Return an existing open revert PR for ``commit_sha``, if one exists."""
    expected_branch = revert_branch_name(commit_sha)
    marker = revert_pr_marker(commit_sha)
    short_sha = commit_sha[:12]
    for pr in open_prs:
        head_ref = str(pr.get("headRefName") or pr.get("head_ref") or "").strip()
        body = str(pr.get("body") or "")
        if head_ref == expected_branch or marker in body:
            return pr
        if head_ref.startswith(REVERT_BRANCH_PREFIX) and short_sha in head_ref:
            return pr
    return None


def find_duplicate_rollforward_issue(
    commit_sha: str,
    open_issues: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Return an existing open roll-forward alert issue for ``commit_sha``, if one exists."""
    marker = rollforward_issue_marker(commit_sha)
    short_sha = commit_sha[:12]
    for issue in open_issues:
        body = str(issue.get("body") or "")
        title = str(issue.get("title") or "")
        if marker in body:
            return issue
        if short_sha in title and "roll-forward" in title.lower():
            return issue
    return None


# ---------------------------------------------------------------------------
# main's own history: the last green run, the candidate commits, newer green runs
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CandidateCommit:
    commit_sha: str
    subject: str
    run_state: str  # A run's conclusion, its status while it has none, or "missing"

    @property
    def verified(self) -> bool:
        """Whether a ``main`` run finished on this commit. A cancelled run says nothing about it."""
        return self.run_state in {"success", "failure", "timed_out"}


@dataclass(frozen=True, slots=True)
class MainHistory:
    """What ``main``'s runs say about a failed commit. With an ``error`` it is incomplete, so nothing is reverted."""

    last_green_sha: str | None = None
    candidates: tuple[CandidateCommit, ...] = ()  # Newest first, starting with the failed commit
    newer_green_sha: str | None = None
    newer_green_url: str | None = None
    error: str | None = None


def _git_lines(args: Sequence[str], cwd: Path | str) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", check=False,
        )
    except OSError as exc:
        raise GitInspectionError(f"Failed to invoke git {args[0]}: {exc}") from exc
    if proc.returncode != 0:
        raise GitInspectionError(f"git {args[0]} failed: {_single_line(proc.stderr) or proc.returncode}")
    # Not splitlines(): a commit subject may hold other characters that Python takes for line ends.
    return [line for line in proc.stdout.split("\n") if line]


def read_main_history(
    commit_sha: str,
    main_runs: Sequence[Mapping[str, Any]] | str | None,
    *,
    cwd: Path | str = ".",
    main_ref: str = "refs/remotes/origin/main",
) -> MainHistory:
    """Combine ``main``'s push runs (``head_sha``, ``status``, ``conclusion``, ``html_url``) with its commits."""
    if not validate_commit_sha(commit_sha):
        raise ValueError(f"Expected 40-character lowercase hex commit SHA, got {commit_sha!r}")
    try:
        runs = parse_existing_github_items(main_runs, kind="main run")
        # %x20 keeps an empty subject on its own line.
        log = _git_lines(
            ["log", "--first-parent", f"--max-count={MAX_HISTORY_COMMITS}", "--format=%H%x20%s", commit_sha], cwd,
        )
    except (IdempotencyCheckError, GitInspectionError) as exc:
        return MainHistory(error=str(exc))

    states: dict[str, str] = {}
    urls: dict[str, str] = {}
    for run in runs:  # Newest first, so the newest run of a commit counts, unless another one was green.
        sha = str(run.get("head_sha") or "")
        state = str(run.get("conclusion") or run.get("status") or "unknown")
        if state == "success" or sha not in states:
            states[sha] = state
            urls[sha] = str(run.get("html_url") or "")

    last_green: str | None = None
    candidates: list[CandidateCommit] = []
    for line in log:
        sha, _, subject = line.partition(" ")
        if sha == commit_sha:
            candidates.append(CandidateCommit(sha, subject, "failure"))
        elif states.get(sha) == "success":
            last_green = sha
            break
        else:
            candidates.append(CandidateCommit(sha, subject, states.get(sha, "missing")))

    error: str | None = None
    newer: list[str] = []
    try:
        if _is_ancestor(commit_sha, main_ref, cwd=cwd):
            newer = _git_lines(["rev-list", "--first-parent", f"{commit_sha}..{main_ref}"], cwd)
        else:
            error = "current main does not contain the failed commit"
    except GitInspectionError as exc:
        error = str(exc)  # Not the same as "no newer commits": current main is unknown.
    newer_green = next((sha for sha in newer if states.get(sha) == "success"), None)
    return MainHistory(
        last_green_sha=last_green,
        candidates=tuple(candidates),
        newer_green_sha=newer_green,
        newer_green_url=urls.get(newer_green or "") or None,
        error=error,
    )


def _is_ancestor(ancestor: str, descendant: str, *, cwd: Path | str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", ancestor, descendant],
            cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", check=False,
        )
    except OSError as exc:
        raise GitInspectionError(f"Failed to invoke git merge-base: {exc}") from exc
    if proc.returncode not in (0, 1):  # 1 is a clear no; anything else is no answer
        raise GitInspectionError(f"git merge-base failed: {_single_line(proc.stderr) or proc.returncode}")
    return proc.returncode == 0


def _is_test_module(path: str) -> bool:
    return path.startswith("tests/") and path.rsplit("/", 1)[-1].startswith("test_") and path.endswith(".py")


def _module_name(path: str) -> str:
    return path.rsplit("/", 1)[-1].removesuffix(".py")


def _read_test_sources(commit_sha: str, cwd: Path | str) -> dict[str, bytes]:
    """Every Python file under ``tests/`` at the commit, by path. One process, because there are thousands of them."""
    try:
        with subprocess.Popen(
            ["git", "archive", "--format=tar", commit_sha, "--", "tests/*.py"],
            cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as proc:
            assert proc.stdout is not None
            timer = Timer(TEST_ARCHIVE_SECONDS, proc.kill)
            timer.start()
            try:
                data = proc.stdout.read(MAX_TEST_ARCHIVE_BYTES + 1)
                if len(data) > MAX_TEST_ARCHIVE_BYTES:
                    proc.kill()
                proc.wait()
            finally:
                timer.cancel()
        if len(data) > MAX_TEST_ARCHIVE_BYTES:
            raise GitInspectionError(f"The test files are larger than {MAX_TEST_ARCHIVE_BYTES} bytes")
        if proc.returncode != 0:
            raise GitInspectionError(f"git archive failed or took too long (exit {proc.returncode})")
        sources: dict[str, bytes] = {}
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for member in archive:
                if not member.isfile():
                    continue
                if member.size > MAX_TEST_FILE_BYTES:
                    raise GitInspectionError(f"{member.name} is larger than {MAX_TEST_FILE_BYTES} bytes")
                content = archive.extractfile(member)
                sources[member.name] = content.read() if content is not None else b""
        return sources
    except (tarfile.TarError, OSError, EOFError, SyntaxError, subprocess.SubprocessError, ValueError) as exc:
        raise GitInspectionError(f"The test files could not be read: {type(exc).__name__}: {exc}") from exc


def modules_behind_tests(commit_sha: str, test_files: Iterable[str], *, cwd: Path | str) -> set[str]:
    """Names of the modules that the test files and every conftest.py import, directly or through other test modules.

    Many test files borrow helpers from another one, such as ``tests/test_browser.py``, and fail when it breaks.
    """
    sources = _read_test_sources(commit_sha, cwd)
    files: dict[str, list[str]] = {}
    for path in sources:
        files.setdefault(_module_name(path), []).append(path)
    waiting = [*test_files, *files.get("conftest", [])]
    names: set[str] = set()
    read: set[str] = set()
    while waiting:
        path = waiting.pop()
        if path in read:
            continue
        if len(read) >= MAX_TEST_FILES_READ:
            raise GitInspectionError(f"The failed tests import more than {MAX_TEST_FILES_READ} test files")
        read.add(path)
        try:
            tree = ast.parse(sources[path])
        except (KeyError, SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            raise GitInspectionError(f"The imports of {path} could not be read: {exc}") from exc
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            imported = [alias.name for alias in node.names]
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
            for name in {part for dotted in imported for part in dotted.split(".")} - names:
                names.add(name)
                waiting.extend(files.get(name, []))
    return names


def why_no_single_culprit(
    history: MainHistory | None,
    *,
    commit_sha: str,
    cwd: Path | str,
    changed_files: Sequence[str],
    failed_nodeids: Sequence[str],
) -> tuple[str, str] | None:
    """Return ``(reason, explanation)`` unless the failed commit is the only one that can have caused the failure."""
    if history is None or history.error is not None:
        detail = f" (`{_code_text(history.error)}`)" if history is not None and history.error else ""
        return "main_history_unavailable", (
            f"The git history or the runs of `main` could not be verified{detail}, so this commit is not proven to be "
            "the cause."
        )
    if history.last_green_sha is None:
        return "no_green_main_run_found", (
            "No green `main` run was found before this commit, so any of the listed commits may have caused this failure."
        )
    if len(history.candidates) > 1:
        unverified = sum(not candidate.verified for candidate in history.candidates)
        return "several_candidate_commits", (
            f"{len(history.candidates)} commits landed since the last green `main` run, and {unverified} of them have no "
            "completed `main` run, so this commit is not proven to be the cause."
        )
    failed_files = {nodeid.partition("::")[0] for nodeid in failed_nodeids}
    if not changed_files or not all(map(_is_test_module, changed_files)) or failed_files & set(changed_files):
        return None
    try:
        behind = modules_behind_tests(commit_sha, failed_files, cwd=cwd)
    except GitInspectionError as exc:
        return "test_imports_unavailable", (
            f"This commit changes only other test files, and whether the failed tests use them could not be verified "
            f"(`{_code_text(str(exc))}`)."
        )
    if not behind & set(map(_module_name, changed_files)):
        return "commit_changes_only_other_tests", (
            "This commit changes only test files, and the failed tests neither are in them nor import them, so it is "
            "unlikely to be the cause. The failure may be older, or it may come and go."
        )
    return None


def _code_text(text: str) -> str:
    """Text that is safe inside a Markdown code span: it can neither mention anyone nor hold a guard marker."""
    return _single_line(text).replace("`", "'").replace("<!--", "<!- -")


def _format_candidates(commit_sha: str, history: MainHistory | None) -> list[str]:
    lines = ["### Candidate commits since the last green `main` run"]
    if history is None or not history.candidates:
        return [*lines, f"- {commit_sha} (the earlier `main` runs could not be read, so this list is incomplete)", ""]
    for candidate in history.candidates[:MAX_LISTED_CANDIDATES]:
        state = {
            "failure": "`main` run failed",
            "missing": "no `main` run",
        }.get(candidate.run_state, f"`main` run {candidate.run_state.replace('_', ' ')}")
        lines.append(f"- {candidate.commit_sha} `{_code_text(candidate.subject) or '(no subject)'}`: {state}")
    hidden = len(history.candidates) - MAX_LISTED_CANDIDATES
    if hidden > 0:
        lines.append(f"- and {hidden} older commits")
    last_green = history.last_green_sha or "none found in the recent runs"
    return [*lines, "", f"Last green `main` run: {last_green}", ""]


def named_failed_tests(body: str) -> tuple[str, ...] | None:
    """Read back the failed tests that an alert names. None means that the list is not as the guard wrote it."""
    lines = [line.rstrip() for line in body.splitlines()]
    starts = [index for index, line in enumerate(lines) if line in (CONFIRMED_TESTS_HEADING, REPORTED_TESTS_HEADING)]
    if len(starts) != 1:
        return None
    bullets: list[str] = []
    for line in lines[starts[0] + 1:]:
        if not line:
            break
        bullets.append(line)
    if bullets == [NO_NAMED_TESTS_BULLET]:
        return ()
    if not bullets or any(not re.fullmatch(r"- `.+`", line) for line in bullets):
        return None
    return tuple(line[3:-1] for line in bullets)


def alerts_cleared_by_green_main(
    commit_sha: str,
    open_issues: Sequence[Mapping[str, Any]],
    *,
    cwd: Path | str = ".",
) -> tuple[int, ...]:
    """Return the guard's own open alerts, for this or an earlier commit, that name no failed test."""
    if not validate_commit_sha(commit_sha):
        raise ValueError(f"Expected 40-character lowercase hex commit SHA, got {commit_sha!r}")
    cleared: list[int] = []
    for issue in open_issues:
        body, number = str(issue.get("body") or ""), issue.get("number")
        markers = ROLLFORWARD_MARKER_RE.findall(body)
        if len(markers) != 1 or type(number) is not int:
            continue
        if not str(issue.get("title") or "").startswith(f"{ROLLFORWARD_TITLE_PREFIX}{markers[0][:12]}"):
            continue
        # A green full-suite run proves named tests passed, while migration-safety alerts
        # remain open until an explicit forward fix.
        if ("### Protected migration files touched" in body
                or "### Why automated revert is blocked" in body
                or named_failed_tests(body) is None):
            continue
        try:
            if _is_ancestor(markers[0], commit_sha, cwd=cwd):
                cleared.append(number)
        except GitInspectionError:
            continue  # Not known to be older, so it stays open
    return tuple(cleared)


@dataclass(frozen=True, slots=True)
class RedMainDecision:
    action: str
    # One of:
    # - "flake_recovered"
    # - "noop_passes_on_main"
    # - "open_revert_pr"
    # - "open_rollforward_issue"
    # - "update_rollforward_issue"
    # - "noop_duplicate_pr"
    # - "noop_duplicate_issue"
    # - "blocked_idempotency_check_failed"
    commit_sha: str
    short_sha: str
    failed_nodeids: tuple[str, ...]
    retry_exit_code: int | None
    changed_files: tuple[str, ...]
    migration_files: tuple[str, ...]
    reason: str
    branch: str | None = None
    base_branch: str | None = None
    title: str | None = None
    body: str | None = None
    labels: tuple[str, ...] = ()
    warning_summary: str | None = None
    existing_url: str | None = None
    duplicate: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "commit_sha": self.commit_sha,
            "short_sha": self.short_sha,
            "failed_nodeids": list(self.failed_nodeids),
            "retry_exit_code": self.retry_exit_code,
            "changed_files": list(self.changed_files),
            "migration_files": list(self.migration_files),
            "reason": self.reason,
            "branch": self.branch,
            "base_branch": self.base_branch,
            "title": self.title,
            "body": self.body,
            "labels": list(self.labels),
            "warning_summary": self.warning_summary,
            "existing_url": self.existing_url,
            "duplicate": self.duplicate,
        }

    def github_output_lines(self) -> list[str]:
        return [
            f"action={self.action}",
            f"commit_sha={self.commit_sha}",
            f"short_sha={self.short_sha}",
            f"branch={self.branch or ''}",
            f"base_branch={self.base_branch or ''}",
            f"duplicate={'true' if self.duplicate else 'false'}",
            f"existing_url={self.existing_url or ''}",
            f"reason={_single_line(self.reason)}",
        ]


def _format_nodeid_bullets(nodeids: Sequence[str]) -> str:
    if not nodeids:
        return NO_NAMED_TESTS_BULLET
    return "\n".join(f"- `{nodeid}`" for nodeid in nodeids)


def _format_rollforward_issue(
    *,
    commit_sha: str,
    short_sha: str,
    migration_files: Sequence[str],
    failed_nodeids: Sequence[str],
    workflow_run_url: str | None,
    workflow_run_id: str | None,
    block_heading: str,
    block_explanation: str,
    retry_confirmed: bool,
    headline_tag: str = "automated revert blocked by migration safety",
    history: MainHistory | None = None,
) -> tuple[str, str]:
    title = f"{ROLLFORWARD_TITLE_PREFIX}{short_sha} ({headline_tag})"
    intro = (
        f"Commit `{commit_sha}` has a confirmed failure on `main` after a targeted single retry."
        if retry_confirmed
        else (
            f"Commit `{commit_sha}` failed CI on `main`, and automated revert was skipped because "
            "the targeted test retry did not produce a confirmed test-failure result."
        )
    )
    lines = [
        "## High-Priority Roll-Forward Alert",
        "",
        intro,
        "",
        f"### {block_heading}",
        block_explanation,
        "",
    ]

    if migration_files:
        lines.extend([
            "### Protected migration files touched",
            *(f"- `{path}`" for path in migration_files),
            "",
        ])

    lines.extend([
        CONFIRMED_TESTS_HEADING if retry_confirmed else REPORTED_TESTS_HEADING,
        _format_nodeid_bullets(failed_nodeids),
        "",
        *_format_candidates(commit_sha, history),
    ])

    if workflow_run_url or workflow_run_id:
        lines.append("### CI Run")
        if workflow_run_url:
            lines.append(f"- Workflow run: {workflow_run_url}")
        if workflow_run_id:
            lines.append(f"- Workflow run ID: `{workflow_run_id}`")
        lines.append("")

    lines.extend([
        "### Next steps",
        "1. Keep LKGR frozen on the last verified green `main` digest.",
        "2. Find the cause among the candidate commits, then open an additive roll-forward fix PR targeting `main`.",
        "",
        rollforward_issue_marker(commit_sha),
    ])
    return title, "\n".join(lines)


def _format_revert_pr(
    *,
    commit_sha: str,
    short_sha: str,
    failed_nodeids: Sequence[str],
    workflow_run_url: str | None,
    workflow_run_id: str | None,
) -> tuple[str, str]:
    title = f"revert: auto-revert {short_sha} after confirmed red main"
    lines = [
        "No issue: automated revert of a commit that turned `main` red.",  # ci.yml's static job asks for such a line.
        "",
        "## Automated Guarded Revert PR",
        "",
        f"Commit `{commit_sha}` failed CI on `main` and failed again on a single targeted retry of the failed tests.",
        "",
        "### Safety checks passed",
        "- Confirmed red on targeted retry (pytest exit code `1` with explicit failed nodeids).",
        "- It is the only commit since the last green `main` run.",
        "- Verified zero files under `migrations/versions/` or `migrations/safety_declarations.json` were modified.",
        "- Opened as a Pull Request targeting `main` (never pushed directly to `main`).",
        "",
        "### Failed test nodeids (confirmed on retry)",
        _format_nodeid_bullets(failed_nodeids),
        "",
    ]
    if workflow_run_url or workflow_run_id:
        lines.append("### CI Run")
        if workflow_run_url:
            lines.append(f"- Workflow run: {workflow_run_url}")
        if workflow_run_id:
            lines.append(f"- Workflow run ID: `{workflow_run_id}`")
        lines.append("")

    lines.append(revert_pr_marker(commit_sha))
    return title, "\n".join(lines)


def _rollforward_or_duplicate(
    *,
    commit_sha: str,
    short_sha: str,
    failed_nodeids: tuple[str, ...],
    retry_exit_code: int | None,
    changed_files: tuple[str, ...],
    migration_files: tuple[str, ...],
    reason: str,
    open_issues: Sequence[Mapping[str, Any]],
    workflow_run_url: str | None,
    workflow_run_id: str | None,
    block_heading: str,
    block_explanation: str,
    retry_confirmed: bool,
    headline_tag: str,
    history: MainHistory | None,
) -> RedMainDecision:
    existing_issue = find_duplicate_rollforward_issue(commit_sha, open_issues)
    # A re-run may fail in other tests. The open alert must name them too: one without names is closed by the next green
    # run. An alert whose list cannot be read was changed by a person and stays as it is.
    named = named_failed_tests(str(existing_issue.get("body") or "")) if existing_issue is not None else None
    update = named is not None and not set(failed_nodeids) <= set(named)
    if named is not None:
        failed_nodeids = _clean_nodeids([*named, *failed_nodeids])
    if existing_issue is not None and not update:
        return RedMainDecision(
            action="noop_duplicate_issue",
            commit_sha=commit_sha,
            short_sha=short_sha,
            failed_nodeids=failed_nodeids,
            retry_exit_code=retry_exit_code,
            changed_files=changed_files,
            migration_files=migration_files,
            reason="duplicate_rollforward_issue_already_open",
            existing_url=str(existing_issue.get("url") or "") or None,
            duplicate=True,
        )

    title, body = _format_rollforward_issue(
        commit_sha=commit_sha,
        short_sha=short_sha,
        migration_files=migration_files,
        failed_nodeids=failed_nodeids,
        workflow_run_url=workflow_run_url,
        workflow_run_id=workflow_run_id,
        block_heading=block_heading,
        block_explanation=block_explanation,
        retry_confirmed=retry_confirmed,
        headline_tag=headline_tag,
        history=history,
    )
    return RedMainDecision(
        action="update_rollforward_issue" if update else "open_rollforward_issue",
        commit_sha=commit_sha,
        short_sha=short_sha,
        failed_nodeids=failed_nodeids,
        retry_exit_code=retry_exit_code,
        changed_files=changed_files,
        migration_files=migration_files,
        reason=reason,
        title=title,
        body=body,
        labels=ROLLFORWARD_LABELS,
        existing_url=(str(existing_issue.get("url") or "") or None) if existing_issue is not None else None,
    )


def decide_red_main_action(
    *,
    commit_sha: str,
    failed_nodeids: Sequence[str],
    retry_exit_code: int | None,
    changed_files: Sequence[str] | None = None,
    cwd: Path | str = ".",
    workflow_run_url: str | None = None,
    workflow_run_id: str | None = None,
    existing_open_prs: Sequence[Mapping[str, Any]] | str | None = (),
    existing_open_issues: Sequence[Mapping[str, Any]] | str | None = (),
    allow_offline_changed_files: bool = False,
    history: MainHistory | None = None,
    main_check_sha: str | None = None,
    main_check_exit_code: int | None = None,
) -> RedMainDecision:
    """Decide whether a red ``main`` run is a recovered flake, revert PR, or roll-forward alert.

    Always inspects git via ``git diff-tree -z`` and unions any caller-supplied
    ``changed_files`` unless ``allow_offline_changed_files=True`` is explicitly
    requested for offline unit tests (where empty paths still fail closed).

    ``main_check_*`` is the result of running the same failed tests on current
    ``main``. Without ``history`` nothing is reverted, because no other commit
    can be ruled out.
    """
    if not validate_commit_sha(commit_sha):
        raise ValueError(f"Expected 40-character lowercase hex commit SHA, got {commit_sha!r}")

    short_sha = commit_sha[:12]
    cleaned_nodeids = _clean_nodeids(failed_nodeids)

    # Step 1: Flake filter (single targeted retry of ONLY the failed nodeids).
    if retry_exit_code == 0 and cleaned_nodeids:
        summary_lines = [
            f"WARNING: Transient CI flake detected on `main` commit `{short_sha}` (`{commit_sha}`).",
            "Targeted single retry of failed nodeids passed; no revert PR or roll-forward issue opened.",
            "Recovered nodeids:",
            *(f"  - {nodeid}" for nodeid in cleaned_nodeids),
        ]
        return RedMainDecision(
            action="flake_recovered",
            commit_sha=commit_sha,
            short_sha=short_sha,
            failed_nodeids=cleaned_nodeids,
            retry_exit_code=retry_exit_code,
            changed_files=(),
            migration_files=(),
            reason="targeted_retry_passed",
            warning_summary="\n".join(summary_lines),
        )

    # Current main: whatever failed here is already gone there.
    fixed_reason: str | None = None
    if history is not None and history.newer_green_sha is not None:
        fixed_reason = "newer_main_run_is_green"
        explanation = f"A newer `main` run is already green, on `{history.newer_green_sha}`"
        explanation += f": {history.newer_green_url}" if history.newer_green_url else "."
    elif cleaned_nodeids and main_check_exit_code == 0 and validate_commit_sha(main_check_sha):
        fixed_reason = "failed_tests_pass_on_current_main"
        explanation = f"The failed tests pass on current `main` (`{main_check_sha}`)."
    if fixed_reason is not None:
        return RedMainDecision(
            action="noop_passes_on_main",
            commit_sha=commit_sha,
            short_sha=short_sha,
            failed_nodeids=cleaned_nodeids,
            retry_exit_code=retry_exit_code,
            changed_files=(),
            migration_files=(),
            reason=fixed_reason,
            warning_summary="\n".join([
                f"Commit `{commit_sha}` failed, but no revert pull request or alert was opened.",
                explanation,
                "",
                "Failed tests of this run:",
                _format_nodeid_bullets(cleaned_nodeids),
            ]),
        )

    # Fail closed if open PR/issue idempotency inputs are blank or malformed.
    try:
        open_prs = parse_existing_github_items(existing_open_prs, kind="open PR")
        open_issues = parse_existing_github_items(existing_open_issues, kind="open issue")
    except IdempotencyCheckError as exc:
        return RedMainDecision(
            action="blocked_idempotency_check_failed",
            commit_sha=commit_sha,
            short_sha=short_sha,
            failed_nodeids=cleaned_nodeids,
            retry_exit_code=retry_exit_code,
            changed_files=(),
            migration_files=(),
            reason=f"idempotency_check_failed: {exc}",
        )

    # Step 2: Inspect changed files from git (unioned with any caller-supplied paths).
    caller_files = {
        normalized
        for raw in (changed_files or ())
        if (normalized := normalize_repo_path(raw, from_git=False))
    }
    inspection_error: str | None = None
    git_files: set[str] = set()
    if not allow_offline_changed_files:
        try:
            git_files = set(get_commit_changed_files(commit_sha, cwd=cwd))
        except GitInspectionError as exc:
            inspection_error = str(exc)

    normalized_files = tuple(sorted(git_files | caller_files))
    migration_files = find_migration_files(normalized_files, from_git=True)

    # Require explicit non-empty failed nodeids AND pytest exit code 1 (test failure)
    # to claim a confirmed test-retry failure.
    retry_confirmed = bool(cleaned_nodeids) and retry_exit_code == 1
    if not retry_confirmed:
        if not cleaned_nodeids:
            detail = "empty_failed_nodeids"
            explain = (
                "No failed pytest nodeids were supplied for the targeted retry "
                f"(retry_exit_code={retry_exit_code!r}). Automated revert is skipped fail-closed "
                "because a reproducible test failure was not confirmed."
            )
        elif retry_exit_code is None:
            detail = "missing_retry_exit_code"
            explain = (
                "No retry exit code was supplied for the targeted retry. Automated revert is "
                "skipped fail-closed because a reproducible test failure was not confirmed."
            )
        else:
            detail = f"non_test_failure_retry_exit_{retry_exit_code}"
            explain = (
                f"Targeted pytest retry exited with code `{retry_exit_code}` instead of `1` "
                "(e.g. pytest interruption, usage error, internal error, or zero collected tests). "
                "Automated revert is skipped fail-closed because a reproducible test failure was not confirmed."
            )
        return _rollforward_or_duplicate(
            commit_sha=commit_sha,
            short_sha=short_sha,
            failed_nodeids=cleaned_nodeids,
            retry_exit_code=retry_exit_code,
            changed_files=normalized_files,
            migration_files=migration_files,
            reason=f"unconfirmed_retry_fail_closed:{detail}",
            open_issues=open_issues,
            workflow_run_url=workflow_run_url,
            workflow_run_id=workflow_run_id,
            block_heading="Why automated revert was skipped",
            block_explanation=explain,
            retry_confirmed=False,
            headline_tag="automated revert skipped: retry unconfirmed",
            history=history,
        )

    if inspection_error is not None:
        return _rollforward_or_duplicate(
            commit_sha=commit_sha,
            short_sha=short_sha,
            failed_nodeids=cleaned_nodeids,
            retry_exit_code=retry_exit_code,
            changed_files=normalized_files,
            migration_files=migration_files,
            reason="commit_inspection_failed_fail_closed_rollforward",
            open_issues=open_issues,
            workflow_run_url=workflow_run_url,
            workflow_run_id=workflow_run_id,
            block_heading="Why automated revert is blocked",
            block_explanation=(
                "Changed files for this commit could not be verified against the migration safety guard "
                f"(`{inspection_error}`). Failing closed under **Hard Product Invariant #3 "
                "(append-only, expand/contract migrations)**, automated revert is blocked."
            ),
            retry_confirmed=True,
            headline_tag="automated revert blocked by migration safety",
            history=history,
        )

    if not normalized_files:
        return _rollforward_or_duplicate(
            commit_sha=commit_sha,
            short_sha=short_sha,
            failed_nodeids=cleaned_nodeids,
            retry_exit_code=retry_exit_code,
            changed_files=(),
            migration_files=(),
            reason="empty_changed_files_fail_closed_rollforward",
            open_issues=open_issues,
            workflow_run_url=workflow_run_url,
            workflow_run_id=workflow_run_id,
            block_heading="Why automated revert is blocked",
            block_explanation=(
                "Zero changed files were detected for this commit. Failing closed under "
                "**Hard Product Invariant #3 (append-only, expand/contract migrations)**, "
                "an empty path set is never treated as proof that no migrations were touched."
            ),
            retry_confirmed=True,
            headline_tag="automated revert blocked: empty changed file set",
            history=history,
        )

    if migration_files:
        return _rollforward_or_duplicate(
            commit_sha=commit_sha,
            short_sha=short_sha,
            failed_nodeids=cleaned_nodeids,
            retry_exit_code=retry_exit_code,
            changed_files=normalized_files,
            migration_files=migration_files,
            reason="migration_files_touched_revert_blocked",
            open_issues=open_issues,
            workflow_run_url=workflow_run_url,
            workflow_run_id=workflow_run_id,
            block_heading="Why automated revert is blocked",
            block_explanation=(
                "This commit touches protected database migration files. Under **Hard Product Invariant #3 "
                "(append-only, expand/contract migrations)**, landed files under `migrations/versions/` and "
                "`migrations/safety_declarations.json` must never be reverted or deleted. "
                "Please author a forward fix (roll-forward PR) instead."
            ),
            retry_confirmed=True,
            headline_tag="automated revert blocked by migration safety",
            history=history,
        )

    # Zero migration files touched -> guarded Revert PR on revert/auto-<short_sha>.
    branch = revert_branch_name(commit_sha)
    existing_pr = find_duplicate_revert_pr(commit_sha, open_prs)
    if existing_pr is not None:
        return RedMainDecision(
            action="noop_duplicate_pr",
            commit_sha=commit_sha,
            short_sha=short_sha,
            failed_nodeids=cleaned_nodeids,
            retry_exit_code=retry_exit_code,
            changed_files=normalized_files,
            migration_files=(),
            reason="duplicate_revert_pr_already_open",
            branch=branch,
            base_branch="main",
            existing_url=str(existing_pr.get("url") or "") or None,
            duplicate=True,
        )

    not_isolated = why_no_single_culprit(
        history, commit_sha=commit_sha, cwd=cwd, changed_files=normalized_files, failed_nodeids=cleaned_nodeids,
    )
    if not_isolated is not None:
        reason, explanation = not_isolated
        return _rollforward_or_duplicate(
            commit_sha=commit_sha,
            short_sha=short_sha,
            failed_nodeids=cleaned_nodeids,
            retry_exit_code=retry_exit_code,
            changed_files=normalized_files,
            migration_files=(),
            reason=f"culprit_not_isolated:{reason}",
            open_issues=open_issues,
            workflow_run_url=workflow_run_url,
            workflow_run_id=workflow_run_id,
            block_heading="Why automated revert was skipped",
            block_explanation=explanation,
            retry_confirmed=True,
            headline_tag="automated revert skipped: cause not isolated",
            history=history,
        )

    title, body = _format_revert_pr(
        commit_sha=commit_sha,
        short_sha=short_sha,
        failed_nodeids=cleaned_nodeids,
        workflow_run_url=workflow_run_url,
        workflow_run_id=workflow_run_id,
    )
    return RedMainDecision(
        action="open_revert_pr",
        commit_sha=commit_sha,
        short_sha=short_sha,
        failed_nodeids=cleaned_nodeids,
        retry_exit_code=retry_exit_code,
        changed_files=normalized_files,
        migration_files=(),
        reason="confirmed_red_without_migrations",
        branch=branch,
        base_branch="main",
        title=title,
        body=body,
        labels=REVERT_PR_LABELS,
    )


@dataclass(frozen=True, slots=True)
class RevertExecutionResult:
    ok: bool
    branch: str
    commit_sha: str
    revert_sha: str | None
    conflicted: bool
    fallback_action: str | None
    message: str

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "branch": self.branch,
            "commit_sha": self.commit_sha,
            "revert_sha": self.revert_sha,
            "conflicted": self.conflicted,
            "fallback_action": self.fallback_action,
            "message": self.message,
        }


def _validate_revert_branch(branch: str) -> None:
    if branch in PROTECTED_BRANCHES or not branch.startswith(REVERT_BRANCH_PREFIX):
        raise ValueError(
            f"Refusing unsafe revert branch {branch!r}; must start with {REVERT_BRANCH_PREFIX!r} and never target main"
        )
    if any(ch.isspace() for ch in branch) or ".." in branch or branch.startswith("-"):
        raise ValueError(f"Invalid git branch name: {branch!r}")


def _capture_head_ref(repo_path: Path | str) -> tuple[str, bool]:
    """Return ``(ref, is_detached)`` for the current HEAD so conflicts can restore it cleanly."""
    sym = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if sym.returncode == 0 and sym.stdout.strip():
        return sym.stdout.strip(), False
    rev = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=True,
    )
    return rev.stdout.strip(), True


def _cleanup_failed_revert_branch(repo_path: Path | str, orig_ref: str, is_detached: bool, branch: str) -> None:
    subprocess.run(
        ["git", "revert", "--abort"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
    )
    restore_cmd = ["git", "checkout", "--quiet", "--detach", orig_ref] if is_detached else ["git", "checkout", "--quiet", orig_ref]
    subprocess.run(restore_cmd, cwd=repo_path, capture_output=True, text=True, check=False)
    subprocess.run(
        ["git", "branch", "-D", branch],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
    )


def create_revert_branch(
    repo_path: Path | str,
    commit_sha: str,
    *,
    branch_name: str | None = None,
    base_ref: str = "HEAD",
    author_name: str = "shiftez-ci-bot",
    author_email: str = "ci-bot@shiftez.invalid",
) -> RevertExecutionResult:
    """Create a dedicated ``revert/auto-<short_sha>`` branch and run ``git revert --no-edit``.

    Enforces defense-in-depth invariants:
    - Refuses protected branches (never commits/pushes directly to ``main``).
    - Re-checks changed files of ``commit_sha`` via ``git diff-tree -z`` and
      refuses any commit touching ``migrations/versions/*`` or
      ``migrations/safety_declarations.json`` or with empty changed files.
    - Aborts cleanly on revert conflict, checks out back to the original ref,
      deletes the partial ``revert/auto-*`` branch, and recommends
      ``open_rollforward_issue``.
    """
    if not validate_commit_sha(commit_sha):
        raise ValueError(f"Expected 40-character lowercase hex commit SHA, got {commit_sha!r}")

    branch = branch_name or revert_branch_name(commit_sha)
    _validate_revert_branch(branch)

    # Defense-in-depth: never revert migration commits or empty path sets even if called directly.
    touched_files = get_commit_changed_files(commit_sha, cwd=repo_path)
    if not touched_files:
        raise MigrationRevertBlockedError(
            f"Automated revert blocked fail-closed: commit {commit_sha} returned no changed files"
        )
    migration_files = find_migration_files(touched_files, from_git=True)
    if migration_files:
        raise MigrationRevertBlockedError(
            f"Automated revert blocked by append-only migration invariant for {commit_sha}: "
            f"{', '.join(migration_files)}"
        )

    parents_proc = subprocess.run(
        ["git", "rev-list", "--parents", "-n", "1", commit_sha],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if parents_proc.returncode != 0:
        raise GitInspectionError(
            f"Unable to inspect parents of {commit_sha}: {_single_line(parents_proc.stderr)}"
        )
    parent_tokens = parents_proc.stdout.strip().split()
    is_merge_commit = len(parent_tokens) > 2

    orig_ref, is_detached = _capture_head_ref(repo_path)

    checkout_proc = subprocess.run(
        ["git", "checkout", "-b", branch, base_ref],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if checkout_proc.returncode != 0:
        return RevertExecutionResult(
            ok=False,
            branch=branch,
            commit_sha=commit_sha,
            revert_sha=None,
            conflicted=False,
            fallback_action="open_rollforward_issue",
            message=f"git checkout -b failed: {_single_line(checkout_proc.stderr)}",
        )

    revert_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
    }
    revert_cmd = ["git", "revert", "--no-edit"]
    if is_merge_commit:
        revert_cmd.extend(["-m", "1"])
    revert_cmd.append(commit_sha)

    revert_proc = subprocess.run(
        revert_cmd,
        cwd=repo_path,
        env=revert_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if revert_proc.returncode != 0:
        _cleanup_failed_revert_branch(repo_path, orig_ref, is_detached, branch)
        return RevertExecutionResult(
            ok=False,
            branch=branch,
            commit_sha=commit_sha,
            revert_sha=None,
            conflicted=True,
            fallback_action="open_rollforward_issue",
            message=f"git revert conflicted and was aborted: {_single_line(revert_proc.stderr or revert_proc.stdout)}",
        )

    head_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=True,
    )
    return RevertExecutionResult(
        ok=True,
        branch=branch,
        commit_sha=commit_sha,
        revert_sha=head_proc.stdout.strip(),
        conflicted=False,
        fallback_action=None,
        message="Reverted commit cleanly on dedicated revert branch",
    )


def apply_revert_execution_fallback(
    decision: RedMainDecision,
    revert_result: RevertExecutionResult,
    *,
    existing_open_issues: Sequence[Mapping[str, Any]] = (),
    workflow_run_url: str | None = None,
    workflow_run_id: str | None = None,
    history: MainHistory | None = None,
) -> RedMainDecision:
    """Downgrade an ``open_revert_pr`` decision to ``open_rollforward_issue`` when git revert fails."""
    if revert_result.ok:
        return decision
    reason = (
        "revert_conflict_fallback_rollforward"
        if revert_result.conflicted
        else "revert_execution_failed_fallback_rollforward"
    )
    return _rollforward_or_duplicate(
        commit_sha=decision.commit_sha,
        short_sha=decision.short_sha,
        failed_nodeids=decision.failed_nodeids,
        retry_exit_code=decision.retry_exit_code,
        changed_files=decision.changed_files,
        migration_files=decision.migration_files,
        reason=reason,
        open_issues=existing_open_issues,
        workflow_run_url=workflow_run_url,
        workflow_run_id=workflow_run_id,
        block_heading="Why automated revert fell back to roll-forward",
        block_explanation=(
            f"Automated `git revert --no-edit` on `{decision.commit_sha}` could not complete cleanly "
            f"(`{revert_result.message}`). The revert was aborted and the temporary branch was removed. "
            "Please author a forward fix (roll-forward PR) targeting `main`."
        ),
        retry_confirmed=True,
        headline_tag="automated revert conflicted",
        history=history,
    )


def publish_revert_pr_commands(
    decision: RedMainDecision,
    *,
    remote: str = "origin",
) -> list[list[str]]:
    """Build exact git push + gh pr create commands (never pushes directly to main)."""
    if decision.action != "open_revert_pr":
        raise ValueError(f"Expected decision.action == 'open_revert_pr', got {decision.action!r}")
    if decision.migration_files:
        raise MigrationRevertBlockedError("Refusing to publish revert PR when migration files were touched")
    if not decision.branch:
        raise ValueError("Decision missing revert branch name")
    _validate_revert_branch(decision.branch)
    if decision.base_branch != "main":
        raise ValueError(f"Revert PR base branch must be 'main', got {decision.base_branch!r}")

    push_cmd = [
        "git",
        "push",
        remote,
        f"refs/heads/{decision.branch}:refs/heads/{decision.branch}",
    ]
    pr_cmd = [
        "gh",
        "pr",
        "create",
        "--base",
        "main",
        "--head",
        decision.branch,
        "--title",
        decision.title or f"revert: auto-revert {decision.short_sha}",
        "--body",
        decision.body or "",
    ]
    for label in decision.labels:
        pr_cmd.extend(["--label", label])
    return [push_cmd, pr_cmd]


def publish_rollforward_issue_command(decision: RedMainDecision) -> list[str]:
    """Build the ``gh issue create`` command for a roll-forward alert issue."""
    if decision.action != "open_rollforward_issue":
        raise ValueError(
            f"Expected decision.action == 'open_rollforward_issue', got {decision.action!r}"
        )
    cmd = [
        "gh",
        "issue",
        "create",
        "--title",
        decision.title or f"{ROLLFORWARD_TITLE_PREFIX}{decision.short_sha}",
        "--body",
        decision.body or "",
    ]
    for label in decision.labels:
        cmd.extend(["--label", label])
    return cmd


def run_commands(
    commands: Sequence[Sequence[str]],
    *,
    cwd: Path | str = ".",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[subprocess.CompletedProcess[str]]:
    """Execute prepared commands sequentially, failing fast on non-zero return codes."""
    results: list[subprocess.CompletedProcess[str]] = []
    for cmd in commands:
        completed = runner(list(cmd), cwd=cwd, capture_output=True, text=True, check=False)
        results.append(completed)
        if completed.returncode != 0:
            raise RuntimeError(
                f"Command failed ({completed.returncode}): {' '.join(cmd)}: "
                f"{_single_line(completed.stderr or completed.stdout)}"
            )
    return results


# ---------------------------------------------------------------------------
# GitHub Output & CLI
# ---------------------------------------------------------------------------


def write_github_output_lines(lines: Sequence[str], output_path: Path | str) -> None:
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        for line in lines:
            handle.write(f"{line}\n")


def _load_optional_json_source(json_text: str | None, file_path: str | None) -> str | None:
    if json_text is not None:
        return json_text
    if file_path is not None:
        path = Path(file_path)
        if not path.exists():
            return None
        return path.read_text(encoding="utf-8")
    return None


def _resolve_cli_idempotency_source(
    json_arg: str | None,
    file_arg: str | None,
) -> Sequence[Mapping[str, Any]] | str | None:
    """Resolve CLI idempotency args; omitted returns ``()``, blank/missing file returns fail-closed string/None."""
    if json_arg is not None:
        return json_arg
    if file_arg is not None:
        path = Path(file_arg)
        if not path.exists():
            return None
        return path.read_text(encoding="utf-8")
    return ()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Immutable LKGR pointer helper and guarded red-main revert/roll-forward engine.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # lkgr-check
    p_check = sub.add_parser("lkgr-check", help="Validate an LKGR JSON record.")
    p_check.add_argument("--record-file", default=None, help="Path to LKGR JSON file.")
    p_check.add_argument("--record-json", default=None, help="Inline LKGR JSON string.")
    p_check.add_argument("--github-output", default=None, help="Path to append GitHub Actions outputs.")

    # lkgr-advance
    p_adv = sub.add_parser("lkgr-advance", help="Advance LKGR on green main or freeze fail-closed.")
    p_adv.add_argument("--ci-conclusion", required=True, help="CI workflow conclusion (e.g. success, failure).")
    p_adv.add_argument("--branch", required=True, help="Git branch name (must be 'main' to advance).")
    p_adv.add_argument("--commit-sha", required=True, help="40-character commit SHA.")
    p_adv.add_argument("--workflow-run-id", required=True, help="GitHub Actions workflow run ID.")
    p_adv.add_argument(
        "--deployable-changed",
        required=True,
        type=_parse_bool,
        help="Whether deployable runtime inputs changed (true|false).",
    )
    p_adv.add_argument("--current-file", default=None, help="Path to existing LKGR JSON file.")
    p_adv.add_argument("--current-json", default=None, help="Inline existing LKGR JSON string.")
    p_adv.add_argument("--image-ref", default=None, help="New digest-pinned image_ref (required if deployable changed).")
    p_adv.add_argument("--digest", default=None, help="New sha256:... image digest (required if deployable changed).")
    p_adv.add_argument("--updated-at", default=None, help="Optional ISO-8601 UTC timestamp override.")
    p_adv.add_argument("--output-file", default=None, help="Atomically write updated LKGR JSON when advanced.")
    p_adv.add_argument("--github-output", default=None, help="Path to append GitHub Actions outputs.")

    # red-main-action
    p_red = sub.add_parser(
        "red-main-action",
        help="Classify a failed main run into flake recovery, guarded revert PR, or migration roll-forward alert.",
    )
    p_red.add_argument("--commit-sha", required=True, help="Offending 40-character commit SHA on main.")
    p_red.add_argument(
        "--retry-exit-code",
        type=int,
        default=None,
        help="Exit code from the single targeted retry of failed nodeids (0 = passed, 1 = confirmed test failure).",
    )
    p_red.add_argument(
        "--failed-nodeid",
        action="append",
        default=[],
        help="Failed pytest nodeid (repeatable).",
    )
    p_red.add_argument(
        "--failed-nodeids-file",
        default=None,
        help="File containing one failed pytest nodeid per line.",
    )
    p_red.add_argument(
        "--changed-file",
        action="append",
        default=None,
        help="Additional changed file path (unioned with git diff-tree -z; never replaces git inspection).",
    )
    p_red.add_argument(
        "--changed-files-file",
        default=None,
        help="File of additional changed file paths (unioned with git diff-tree -z; never replaces git inspection).",
    )
    p_red.add_argument("--cwd", default=".", help="Git repository directory (default: current directory).")
    p_red.add_argument("--workflow-run-url", default=None, help="Optional CI run URL for PR/issue body.")
    p_red.add_argument("--workflow-run-id", default=None, help="Optional CI run ID for PR/issue body.")
    p_red.add_argument(
        "--existing-prs-json",
        default=None,
        help="Optional JSON array of existing open PRs for idempotency checks (blank/invalid fails closed).",
    )
    p_red.add_argument(
        "--existing-prs-file",
        default=None,
        help="Optional file containing JSON array of existing open PRs (missing/blank/invalid fails closed).",
    )
    p_red.add_argument(
        "--existing-issues-json",
        default=None,
        help="Optional JSON array of existing open issues for idempotency checks (blank/invalid fails closed).",
    )
    p_red.add_argument(
        "--existing-issues-file",
        default=None,
        help="Optional file containing JSON array of existing open issues (missing/blank/invalid fails closed).",
    )
    p_red.add_argument(
        "--main-runs-json",
        default=None,
        help="JSON array of main's push runs, newest first (missing/blank/invalid never reverts).",
    )
    p_red.add_argument("--main-runs-file", default=None, help="File with the same JSON array as --main-runs-json.")
    p_red.add_argument("--main-ref", default="refs/remotes/origin/main", help="Git ref of current main.")
    p_red.add_argument("--main-check-sha", default=None, help="Commit of current main the failed tests ran on again.")
    p_red.add_argument(
        "--main-check-exit-code",
        type=int,
        default=None,
        help="Exit code of the failed tests on current main (0 = they pass there, so nothing is opened).",
    )
    p_red.add_argument(
        "--execute-revert",
        action="store_true",
        help="When action is open_revert_pr, locally create the revert branch and run git revert --no-edit.",
    )
    p_red.add_argument("--github-output", default=None, help="Path to append GitHub Actions outputs.")
    p_red.add_argument("--step-summary", default=None, help="Optional path to append markdown summary.")

    # green-main-cleanup
    p_green = sub.add_parser(
        "green-main-cleanup",
        help="Name the open roll-forward alerts that a green main run closes: older ones without a failed test.",
    )
    p_green.add_argument("--commit-sha", required=True, help="40-character commit SHA of the green main run.")
    p_green.add_argument("--workflow-run-url", required=True, help="URL of the green main run.")
    p_green.add_argument("--existing-issues-file", required=True, help="File with a JSON array of open issues.")
    p_green.add_argument("--cwd", default=".", help="Git repository directory (default: current directory).")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "green-main-cleanup":
        issues = parse_existing_github_items(
            Path(args.existing_issues_file).read_text(encoding="utf-8"), kind="open issue",
        )
        print(json.dumps({
            "close": alerts_cleared_by_green_main(args.commit_sha, issues, cwd=args.cwd),
            "comment": (
                f"`main` is green at {args.commit_sha}: {args.workflow_run_url}\n\n"
                "This alert names no failed test, so there is nothing left to follow up."
            ),
        }, indent=2, sort_keys=True))
        return 0

    github_output = args.github_output if args.github_output is not None else os.environ.get("GITHUB_OUTPUT")

    if args.command == "lkgr-check":
        raw = _load_optional_json_source(args.record_json, args.record_file)
        result = check_lkgr_record(raw)
        if github_output:
            write_github_output_lines(result.github_output_lines(), github_output)
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        return 0 if result.valid else 1

    if args.command == "lkgr-advance":
        raw_current = _load_optional_json_source(args.current_json, args.current_file)
        result = advance_lkgr(
            ci_conclusion=args.ci_conclusion,
            branch=args.branch,
            commit_sha=args.commit_sha,
            workflow_run_id=args.workflow_run_id,
            deployable_changed=args.deployable_changed,
            current_record=raw_current,
            image_ref=args.image_ref,
            digest=args.digest,
            updated_at=args.updated_at,
        )
        if result.advanced and result.record is not None and args.output_file:
            write_lkgr_record_atomic(result.record, args.output_file)
        if github_output:
            write_github_output_lines(result.github_output_lines(), github_output)
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        return 0

    if args.command == "red-main-action":
        nodeids = list(args.failed_nodeid or [])
        if args.failed_nodeids_file:
            nodeids.extend(Path(args.failed_nodeids_file).read_text(encoding="utf-8").splitlines())

        changed_files: list[str] | None = None
        if args.changed_file is not None or args.changed_files_file is not None:
            changed_files = list(args.changed_file or [])
            if args.changed_files_file:
                changed_files.extend(Path(args.changed_files_file).read_text(encoding="utf-8").splitlines())

        open_prs_source = _resolve_cli_idempotency_source(args.existing_prs_json, args.existing_prs_file)
        open_issues_source = _resolve_cli_idempotency_source(args.existing_issues_json, args.existing_issues_file)

        history = read_main_history(
            args.commit_sha,
            _load_optional_json_source(args.main_runs_json, args.main_runs_file),
            cwd=args.cwd,
            main_ref=args.main_ref,
        )
        decision = decide_red_main_action(
            commit_sha=args.commit_sha,
            failed_nodeids=nodeids,
            retry_exit_code=args.retry_exit_code,
            changed_files=changed_files,
            cwd=args.cwd,
            workflow_run_url=args.workflow_run_url,
            workflow_run_id=args.workflow_run_id,
            existing_open_prs=open_prs_source,
            existing_open_issues=open_issues_source,
            allow_offline_changed_files=False,
            history=history,
            main_check_sha=args.main_check_sha,
            main_check_exit_code=args.main_check_exit_code,
        )

        revert_payload: dict[str, object] | None = None
        if args.execute_revert and decision.action == "open_revert_pr":
            revert_res = create_revert_branch(args.cwd, decision.commit_sha, branch_name=decision.branch)
            revert_payload = revert_res.to_dict()
            if not revert_res.ok:
                open_issues_parsed = parse_existing_github_items(open_issues_source, kind="open issue")
                decision = apply_revert_execution_fallback(
                    decision,
                    revert_res,
                    existing_open_issues=open_issues_parsed,
                    workflow_run_url=args.workflow_run_url,
                    workflow_run_id=args.workflow_run_id,
                    history=history,
                )

        payload = decision.to_dict()
        if revert_payload is not None:
            payload["revert_execution"] = revert_payload

        if github_output:
            write_github_output_lines(decision.github_output_lines(), github_output)
        if args.step_summary and decision.warning_summary:
            summary_path = Path(args.step_summary)
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            with summary_path.open("a", encoding="utf-8") as handle:
                handle.write(decision.warning_summary + "\n")

        print(json.dumps(payload, indent=2, sort_keys=True))
        return 1 if decision.action == "blocked_idempotency_check_failed" else 0

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
