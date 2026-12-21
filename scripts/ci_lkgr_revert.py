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
      2. Migration safety guard (Invariant #3): commits touching
         ``migrations/versions/*`` or ``migrations/safety_declarations.json``
         NEVER open a Revert PR; they open a high-priority roll-forward alert
         issue instead.
      3. Guarded Revert PR: non-migration confirmed failures open an idempotent
         PR on ``revert/auto-<short_sha>`` targeting ``main`` — NEVER pushing
         directly to ``main``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile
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
PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "master"})

ROLLFORWARD_LABELS: tuple[str, ...] = ("kind:bug", "priority:high", "migration-roll-forward")
REVERT_PR_LABELS: tuple[str, ...] = ("kind:bug", "auto-revert")


class GitInspectionError(RuntimeError):
    """Raised when git commit inspection fails."""


class MigrationRevertBlockedError(RuntimeError):
    """Raised when automated revert is blocked by the append-only migration invariant."""


def _single_line(text: str) -> str:
    return " ".join(text.replace("\r", " ").replace("\n", " ").split())


def normalize_repo_path(path: str) -> str:
    """Normalize a repository-relative path to POSIX form without leading './'."""
    cleaned = path.strip().replace("\\", "/")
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
    if type(value) is not str or not value.strip():
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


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


def is_migration_safety_path(path: str) -> bool:
    """Return True when ``path`` is protected by the append-only migration invariant."""
    normalized = normalize_repo_path(path)
    return normalized.startswith(MIGRATION_VERSIONS_PREFIX) or normalized == MIGRATION_SAFETY_FILE


def find_migration_files(paths: Iterable[str]) -> tuple[str, ...]:
    """Return sorted unique migration-safety paths found in ``paths``."""
    return tuple(
        sorted({
            normalized
            for raw in paths
            if (normalized := normalize_repo_path(raw)) and is_migration_safety_path(normalized)
        })
    )


def get_commit_changed_files(commit_sha: str, *, cwd: Path | str = ".") -> tuple[str, ...]:
    """Return sorted unique paths touched by ``commit_sha`` using git diff-tree."""
    if not validate_commit_sha(commit_sha):
        raise GitInspectionError(f"Invalid commit SHA: {commit_sha!r}")
    try:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "diff-tree",
                "--root",
                "--no-commit-id",
                "--name-only",
                "-r",
                "-m",
                commit_sha,
            ],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitInspectionError(f"Failed to invoke git diff-tree: {exc}") from exc

    if proc.returncode != 0:
        detail = _single_line(proc.stderr) or f"exit {proc.returncode}"
        raise GitInspectionError(f"git diff-tree failed for {commit_sha}: {detail}")

    return tuple(
        sorted({
            normalized
            for line in proc.stdout.splitlines()
            if (normalized := normalize_repo_path(line))
        })
    )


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


@dataclass(frozen=True, slots=True)
class RedMainDecision:
    action: str  # "flake_recovered" | "open_revert_pr" | "open_rollforward_issue" | "noop_duplicate_pr" | "noop_duplicate_issue"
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
        return "- _(no individual pytest nodeids reported)_"
    return "\n".join(f"- `{nodeid}`" for nodeid in nodeids)


def _format_rollforward_issue(
    *,
    commit_sha: str,
    short_sha: str,
    migration_files: Sequence[str],
    failed_nodeids: Sequence[str],
    workflow_run_url: str | None,
    workflow_run_id: str | None,
    inspection_error: str | None = None,
) -> tuple[str, str]:
    title = f"[Roll-Forward Alert] Red main on {short_sha} (automated revert blocked by migration safety)"
    lines = [
        "## High-Priority Roll-Forward Alert",
        "",
        f"Commit `{commit_sha}` caused a confirmed failure on `main` after a targeted single retry.",
        "",
    ]
    if inspection_error:
        lines.extend([
            "### Why automated revert is blocked",
            (
                "Changed files for this commit could not be verified against the migration safety guard "
                f"(`{inspection_error}`). Failing closed under **Hard Product Invariant #3 "
                "(append-only, expand/contract migrations)**, automated revert is blocked."
            ),
            "",
        ])
    else:
        lines.extend([
            "### Why automated revert is blocked",
            (
                "This commit touches protected database migration files. Under **Hard Product Invariant #3 "
                "(append-only, expand/contract migrations)**, landed files under `migrations/versions/` and "
                "`migrations/safety_declarations.json` must never be reverted or deleted. "
                "Please author a forward fix (roll-forward PR) instead."
            ),
            "",
            "### Protected migration files touched",
            *(f"- `{path}`" for path in migration_files),
            "",
        ])

    lines.extend([
        "### Failed test nodeids (confirmed on retry)",
        _format_nodeid_bullets(failed_nodeids),
        "",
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
        "2. Open an additive roll-forward fix PR targeting `main`.",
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
        "## Automated Guarded Revert PR",
        "",
        f"Commit `{commit_sha}` failed CI on `main` and failed again on a single targeted retry of the failed tests.",
        "",
        "### Safety checks passed",
        "- Confirmed red on targeted retry (not a transient single-run flake).",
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


def decide_red_main_action(
    *,
    commit_sha: str,
    failed_nodeids: Sequence[str],
    retry_exit_code: int | None,
    changed_files: Sequence[str] | None = None,
    cwd: Path | str = ".",
    workflow_run_url: str | None = None,
    workflow_run_id: str | None = None,
    existing_open_prs: Sequence[Mapping[str, Any]] = (),
    existing_open_issues: Sequence[Mapping[str, Any]] = (),
) -> RedMainDecision:
    """Decide whether a red ``main`` run is a recovered flake, revert PR, or roll-forward alert."""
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

    # Step 2: Confirmed red -> inspect changed files against migration safety guard.
    inspection_error: str | None = None
    if changed_files is not None:
        normalized_files = tuple(
            sorted({
                normalized for raw in changed_files if (normalized := normalize_repo_path(raw))
            })
        )
    else:
        try:
            normalized_files = get_commit_changed_files(commit_sha, cwd=cwd)
        except GitInspectionError as exc:
            normalized_files = ()
            inspection_error = str(exc)

    migration_files = find_migration_files(normalized_files)

    if inspection_error is not None or migration_files:
        existing_issue = find_duplicate_rollforward_issue(commit_sha, existing_open_issues)
        if existing_issue is not None:
            return RedMainDecision(
                action="noop_duplicate_issue",
                commit_sha=commit_sha,
                short_sha=short_sha,
                failed_nodeids=cleaned_nodeids,
                retry_exit_code=retry_exit_code,
                changed_files=normalized_files,
                migration_files=migration_files,
                reason="duplicate_rollforward_issue_already_open",
                existing_url=str(existing_issue.get("url") or "") or None,
                duplicate=True,
            )

        title, body = _format_rollforward_issue(
            commit_sha=commit_sha,
            short_sha=short_sha,
            migration_files=migration_files,
            failed_nodeids=cleaned_nodeids,
            workflow_run_url=workflow_run_url,
            workflow_run_id=workflow_run_id,
            inspection_error=inspection_error,
        )
        reason = (
            "commit_inspection_failed_fail_closed_rollforward"
            if inspection_error is not None
            else "migration_files_touched_revert_blocked"
        )
        return RedMainDecision(
            action="open_rollforward_issue",
            commit_sha=commit_sha,
            short_sha=short_sha,
            failed_nodeids=cleaned_nodeids,
            retry_exit_code=retry_exit_code,
            changed_files=normalized_files,
            migration_files=migration_files,
            reason=reason,
            title=title,
            body=body,
            labels=ROLLFORWARD_LABELS,
        )

    # Zero migration files touched -> guarded Revert PR on revert/auto-<short_sha>.
    branch = revert_branch_name(commit_sha)
    existing_pr = find_duplicate_revert_pr(commit_sha, existing_open_prs)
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
    - Re-checks changed files of ``commit_sha`` and refuses any commit touching
      ``migrations/versions/*`` or ``migrations/safety_declarations.json``.
    - Aborts cleanly on revert conflict and recommends ``open_rollforward_issue``.
    """
    if not validate_commit_sha(commit_sha):
        raise ValueError(f"Expected 40-character lowercase hex commit SHA, got {commit_sha!r}")

    branch = branch_name or revert_branch_name(commit_sha)
    _validate_revert_branch(branch)

    # Defense-in-depth: never revert migration commits even if called directly.
    touched_files = get_commit_changed_files(commit_sha, cwd=repo_path)
    migration_files = find_migration_files(touched_files)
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
        subprocess.run(
            ["git", "revert", "--abort"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=False,
        )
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
        decision.title or f"[Roll-Forward Alert] Red main on {decision.short_sha}",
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


def _load_optional_json_list(raw: str | None) -> list[dict[str, Any]]:
    if not raw or not raw.strip():
        return []
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise ValueError("Expected a JSON array")
    return [item for item in parsed if isinstance(item, dict)]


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
        help="Exit code from the single targeted retry of failed nodeids (0 = passed).",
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
        help="Explicit changed file of commit_sha (repeatable; bypasses git diff-tree).",
    )
    p_red.add_argument(
        "--changed-files-file",
        default=None,
        help="File containing one changed file path per line (bypasses git diff-tree).",
    )
    p_red.add_argument("--cwd", default=".", help="Git repository directory (default: current directory).")
    p_red.add_argument("--workflow-run-url", default=None, help="Optional CI run URL for PR/issue body.")
    p_red.add_argument("--workflow-run-id", default=None, help="Optional CI run ID for PR/issue body.")
    p_red.add_argument(
        "--existing-prs-json",
        default=None,
        help="Optional JSON array of existing open PRs for idempotency checks.",
    )
    p_red.add_argument(
        "--existing-issues-json",
        default=None,
        help="Optional JSON array of existing open issues for idempotency checks.",
    )
    p_red.add_argument(
        "--execute-revert",
        action="store_true",
        help="When action is open_revert_pr, locally create the revert branch and run git revert --no-edit.",
    )
    p_red.add_argument("--github-output", default=None, help="Path to append GitHub Actions outputs.")
    p_red.add_argument("--step-summary", default=None, help="Optional path to append markdown summary.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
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

        open_prs = _load_optional_json_list(args.existing_prs_json)
        open_issues = _load_optional_json_list(args.existing_issues_json)

        decision = decide_red_main_action(
            commit_sha=args.commit_sha,
            failed_nodeids=nodeids,
            retry_exit_code=args.retry_exit_code,
            changed_files=changed_files,
            cwd=args.cwd,
            workflow_run_url=args.workflow_run_url,
            workflow_run_id=args.workflow_run_id,
            existing_open_prs=open_prs,
            existing_open_issues=open_issues,
        )

        payload = decision.to_dict()
        if args.execute_revert and decision.action == "open_revert_pr":
            revert_res = create_revert_branch(args.cwd, decision.commit_sha, branch_name=decision.branch)
            payload["revert_execution"] = revert_res.to_dict()

        if github_output:
            write_github_output_lines(decision.github_output_lines(), github_output)
        if args.step_summary and decision.warning_summary:
            summary_path = Path(args.step_summary)
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            with summary_path.open("a", encoding="utf-8") as handle:
                handle.write(decision.warning_summary + "\n")

        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
