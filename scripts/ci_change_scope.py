#!/usr/bin/env python3
"""Change-aware detector for deployable runtime inputs between two git commits.

Used by CI and release workflows to determine whether a green ``main`` commit
changes runtime/container build inputs or can reuse the existing verified LKGR
image digest. Always fails closed (``deployable_changed=True``) when the base
commit is missing, unknown, or ``git diff`` cannot be computed.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys

DEPLOYABLE_PREFIXES: tuple[str, ...] = (
    "apps/",
    "packages/",
    "migrations/",
    "infra/",
    "requirements/",
    "scripts/",
)

DEPLOYABLE_ROOT_FILES: frozenset[str] = frozenset({
    "package.json",
    "package-lock.json",
    "alembic.ini",
    "pyproject.toml",
})

EXCLUDED_PREFIXES: tuple[str, ...] = (
    "tests/",
    "docs/",
    ".github/",
)

_ZERO_SHA_RE = re.compile(r"^0+$")


def normalize_repo_path(path: str) -> str:
    """Normalize a repository-relative path to POSIX form without leading './'."""
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def is_deployable_path(path: str) -> bool:
    """Return True when ``path`` affects the built runtime image or migrations."""
    normalized = normalize_repo_path(path)
    if not normalized:
        return False
    lowered = normalized.lower()
    if lowered.endswith(".md"):
        return False
    if normalized.startswith(EXCLUDED_PREFIXES):
        return False
    if normalized in DEPLOYABLE_ROOT_FILES:
        return True
    return normalized.startswith(DEPLOYABLE_PREFIXES)


def _single_line(text: str) -> str:
    return " ".join(text.replace("\r", " ").replace("\n", " ").split())


@dataclass(frozen=True, slots=True)
class ChangeScopeResult:
    deployable_changed: bool
    changed_count: int
    total_changed_count: int
    reason: str
    deployable_files: tuple[str, ...] = ()
    ignored_files: tuple[str, ...] = ()
    fail_closed: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "deployable_changed": self.deployable_changed,
            "changed_count": self.changed_count,
            "total_changed_count": self.total_changed_count,
            "reason": self.reason,
            "deployable_files": list(self.deployable_files),
            "ignored_files": list(self.ignored_files),
            "fail_closed": self.fail_closed,
        }

    def github_output_lines(self) -> list[str]:
        return [
            f"deployable_changed={'true' if self.deployable_changed else 'false'}",
            f"changed_count={self.changed_count}",
            f"reason={_single_line(self.reason)}",
        ]


def classify_changed_paths(paths: Iterable[str]) -> ChangeScopeResult:
    """Classify an explicit iterable of repository-relative changed paths."""
    unique_paths = sorted({
        normalized for raw in paths if (normalized := normalize_repo_path(raw))
    })
    deployable = tuple(p for p in unique_paths if is_deployable_path(p))
    ignored = tuple(p for p in unique_paths if not is_deployable_path(p))

    if deployable:
        reason = f"deployable_paths_changed ({len(deployable)}/{len(unique_paths)})"
        return ChangeScopeResult(
            deployable_changed=True,
            changed_count=len(deployable),
            total_changed_count=len(unique_paths),
            reason=reason,
            deployable_files=deployable,
            ignored_files=ignored,
            fail_closed=False,
        )

    if ignored:
        return ChangeScopeResult(
            deployable_changed=False,
            changed_count=0,
            total_changed_count=len(unique_paths),
            reason=f"non_deployable_only ({len(ignored)} ignored)",
            deployable_files=(),
            ignored_files=ignored,
            fail_closed=False,
        )

    return ChangeScopeResult(
        deployable_changed=False,
        changed_count=0,
        total_changed_count=0,
        reason="no_files_changed",
        deployable_files=(),
        ignored_files=(),
        fail_closed=False,
    )


def _fail_closed(reason: str) -> ChangeScopeResult:
    return ChangeScopeResult(
        deployable_changed=True,
        changed_count=0,
        total_changed_count=0,
        reason=f"fail_closed: {_single_line(reason)}",
        deployable_files=(),
        ignored_files=(),
        fail_closed=True,
    )


def _resolve_commit(ref: str, *, cwd: Path | str) -> str | None:
    if ref.startswith("-"):
        return None
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    resolved = proc.stdout.strip()
    return resolved or None


def detect_deployable_changes(
    base_sha: str | None,
    head_sha: str | None = "HEAD",
    *,
    cwd: Path | str = ".",
) -> ChangeScopeResult:
    """Compare ``base_sha`` to ``head_sha`` in git, failing closed on any ambiguity."""
    base = (base_sha or "").strip()
    head = (head_sha or "").strip()

    if not base or _ZERO_SHA_RE.fullmatch(base):
        return _fail_closed("missing_base_sha")
    if not head or _ZERO_SHA_RE.fullmatch(head):
        return _fail_closed("missing_head_sha")

    resolved_base = _resolve_commit(base, cwd=cwd)
    if resolved_base is None:
        return _fail_closed("unknown_base_sha")

    resolved_head = _resolve_commit(head, cwd=cwd)
    if resolved_head is None:
        return _fail_closed("unknown_head_sha")

    try:
        diff_proc = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "diff",
                "--name-only",
                "--no-renames",
                resolved_base,
                resolved_head,
            ],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _fail_closed(f"git_diff_error: {exc}")

    if diff_proc.returncode != 0:
        detail = _single_line(diff_proc.stderr) or f"exit {diff_proc.returncode}"
        return _fail_closed(f"git_diff_failed: {detail}")

    changed_paths = [line for line in diff_proc.stdout.splitlines() if line.strip()]
    return classify_changed_paths(changed_paths)


def write_github_output(result: ChangeScopeResult, output_path: Path | str) -> None:
    """Append GitHub Actions step outputs to ``output_path``."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        for line in result.github_output_lines():
            handle.write(f"{line}\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Classify whether deployable runtime inputs changed between two commits or in a path list.",
    )
    parser.add_argument("--base-sha", default="", help="Base commit SHA (for example, previous LKGR commit).")
    parser.add_argument("--head-sha", default="HEAD", help="Head commit SHA or ref (default: HEAD).")
    parser.add_argument(
        "--paths",
        nargs="*",
        default=None,
        help="Explicit changed repository-relative file paths (bypasses git diff).",
    )
    parser.add_argument(
        "--paths-file",
        default=None,
        help="Read newline-separated changed paths from a file ('-' for stdin); bypasses git diff.",
    )
    parser.add_argument("--cwd", default=".", help="Git working tree directory (default: current directory).")
    parser.add_argument(
        "--github-output",
        default=None,
        help="Optional path to append GitHub Actions outputs (defaults to $GITHUB_OUTPUT if set).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.paths is not None and args.paths_file is not None:
        parser.error("Use either --paths or --paths-file, not both.")

    if args.paths is not None:
        result = classify_changed_paths(args.paths)
    elif args.paths_file is not None:
        if args.paths_file == "-":
            raw_lines = sys.stdin.read().splitlines()
        else:
            raw_lines = Path(args.paths_file).read_text(encoding="utf-8").splitlines()
        result = classify_changed_paths(raw_lines)
    else:
        result = detect_deployable_changes(args.base_sha, args.head_sha, cwd=args.cwd)

    github_output = args.github_output if args.github_output is not None else os.environ.get("GITHUB_OUTPUT")
    if github_output:
        write_github_output(result, github_output)

    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
