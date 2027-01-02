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

DEPLOYABLE_EXACT_FILES: frozenset[str] = frozenset({
    "package.json",
    "package-lock.json",
    "alembic.ini",
    "pyproject.toml",
    ".dockerignore",
    ".gitmodules",
    ".github/workflows/release.yml",
})

# Keep legacy alias for any callers importing DEPLOYABLE_ROOT_FILES.
DEPLOYABLE_ROOT_FILES: frozenset[str] = DEPLOYABLE_EXACT_FILES

EXCLUDED_PREFIXES: tuple[str, ...] = (
    "tests/",
    "docs/",
    ".github/",
)

PR_TIER_DOCS_ONLY = "docs_only"
PR_TIER_TESTS_ONLY = "tests_only"
PR_TIER_STANDARD = "standard"

# Shared test harnesses and seed fixtures that must never enter the tests-only fast path.
TEST_INFRA_EXACT_FILES: frozenset[str] = frozenset({
    "tests/conftest.py",
    "tests/unit_seed.py",
    "tests/test_browser.py",
    "tests/browser_seed.py",
})

_DOCS_EXTENSIONS: frozenset[str] = frozenset({
    ".md",
    ".txt",
    ".rst",
    ".png",
    ".svg",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
})

_ZERO_SHA_RE = re.compile(r"^0+$")
_GITLINK_MODE = "160000"


def _has_unsafe_path_parts(path: str, *, allow_leading_dot_slash: bool = True) -> bool:
    if not path or not path.strip():
        return True
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return True
    if path.startswith("/") or path.endswith("/") or "\\" in path or "//" in path:
        return True
    cleaned = path
    if allow_leading_dot_slash:
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/"):
        return True
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return True
    p = Path(cleaned)
    return p.is_absolute() or ".." in p.parts


def is_docs_only_path(path: str, *, from_git: bool = False) -> bool:
    """Return True when ``path`` is a pure documentation file that cannot change runtime, tests, or config."""
    if _has_unsafe_path_parts(path, allow_leading_dot_slash=not from_git):
        return False
    normalized = normalize_repo_path(path, from_git=from_git)
    if _has_unsafe_path_parts(normalized, allow_leading_dot_slash=False):
        return False
    p = Path(normalized)
    posix = p.as_posix()
    if (
        normalized in DEPLOYABLE_EXACT_FILES
        or posix in DEPLOYABLE_EXACT_FILES
        or normalized.startswith(DEPLOYABLE_PREFIXES)
        or posix.startswith(DEPLOYABLE_PREFIXES)
    ):
        return False
    suffix = p.suffix.lower()
    if suffix == ".md":
        return True
    return posix.startswith("docs/") and suffix in _DOCS_EXTENSIONS


def is_isolated_test_path(path: str, *, from_git: bool = False) -> bool:
    """Return True when ``path`` is an isolated ``tests/**/test_*.py`` module eligible for tests-only fast-path.

    Excludes any ``conftest.py``, shared harness/seed/support helper modules, non-Python files, and paths outside
    ``tests/``.
    """
    if _has_unsafe_path_parts(path, allow_leading_dot_slash=not from_git):
        return False
    normalized = normalize_repo_path(path, from_git=from_git)
    if _has_unsafe_path_parts(normalized, allow_leading_dot_slash=False):
        return False
    p = Path(normalized)
    posix = p.as_posix()
    if normalized in TEST_INFRA_EXACT_FILES or posix in TEST_INFRA_EXACT_FILES:
        return False
    if not p.parts or p.parts[0] != "tests":
        return False
    if p.name == "conftest.py" or p.suffix != ".py":
        return False
    if p.name.endswith(("_seed.py", "_support.py")):
        return False
    return p.name.startswith("test_")


def classify_pr_tier(
    paths: Iterable[str],
    *,
    from_git: bool = False,
    submodule_paths: Iterable[str] = (),
) -> str:
    """Classify changed PR paths into ``docs_only``, ``tests_only``, or ``standard`` (fail closed).

    Empty inputs, malformed paths, submodules, deployable/runtime/config/workflow paths, or shared test
    infrastructure always fail closed to ``standard``.
    """
    raw_paths = list(paths)
    if not raw_paths:
        return PR_TIER_STANDARD
    submodules = {
        normalized
        for raw in submodule_paths
        if (normalized := normalize_repo_path(raw, from_git=from_git))
    }
    if submodules:
        return PR_TIER_STANDARD

    has_test = False
    for raw in raw_paths:
        if not isinstance(raw, str):
            return PR_TIER_STANDARD
        if _has_unsafe_path_parts(raw, allow_leading_dot_slash=not from_git):
            return PR_TIER_STANDARD
        normalized = normalize_repo_path(raw, from_git=from_git)
        if _has_unsafe_path_parts(normalized, allow_leading_dot_slash=False):
            return PR_TIER_STANDARD
        if is_deployable_path(normalized, from_git=True):
            return PR_TIER_STANDARD
        if is_isolated_test_path(normalized, from_git=True):
            has_test = True
            continue
        if is_docs_only_path(normalized, from_git=True):
            continue
        return PR_TIER_STANDARD

    return PR_TIER_TESTS_ONLY if has_test else PR_TIER_DOCS_ONLY


def normalize_repo_path(path: str, *, from_git: bool = False) -> str:
    """Normalize a repository-relative path without stripping quotes or rewriting backslashes.

    Paths sourced from ``git -z`` are already exact repo-relative POSIX paths and
    are returned verbatim so special characters (quotes, tabs, backslashes) are
    never mangled.
    """
    if from_git:
        return path
    if not path.strip():
        return ""
    cleaned = path.strip("\r\n")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def is_deployable_path(path: str, *, from_git: bool = False, is_submodule: bool = False) -> bool:
    """Return True when ``path`` affects the built runtime image, submodules, or migrations."""
    normalized = normalize_repo_path(path, from_git=from_git)
    if not normalized:
        return False
    if is_submodule:
        return True
    if normalized in DEPLOYABLE_EXACT_FILES:
        return True
    if normalized.lower().endswith(".md"):
        return False
    if normalized.startswith(EXCLUDED_PREFIXES):
        return False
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


def classify_changed_paths(
    paths: Iterable[str],
    *,
    from_git: bool = False,
    submodule_paths: Iterable[str] = (),
) -> ChangeScopeResult:
    """Classify an explicit iterable of repository-relative changed paths."""
    submodules = {
        normalized
        for raw in submodule_paths
        if (normalized := normalize_repo_path(raw, from_git=from_git))
    }
    unique_paths = sorted({
        normalized for raw in paths if (normalized := normalize_repo_path(raw, from_git=from_git))
    })
    deployable = tuple(
        p
        for p in unique_paths
        if is_deployable_path(p, from_git=from_git, is_submodule=p in submodules)
    )
    ignored = tuple(
        p
        for p in unique_paths
        if not is_deployable_path(p, from_git=from_git, is_submodule=p in submodules)
    )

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


def parse_git_raw_nul_diff(stdout: bytes) -> tuple[list[str], set[str]]:
    """Parse ``git diff --raw -z --no-renames`` output into (paths, submodule_paths).

    Raises ``ValueError`` if the stream format is malformed so callers fail closed.
    """
    if not stdout:
        return [], set()

    tokens = stdout.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    if len(tokens) % 2 != 0:
        raise ValueError("Malformed NUL-delimited git diff --raw output (odd token count)")

    paths: list[str] = []
    submodules: set[str] = set()
    for idx in range(0, len(tokens), 2):
        meta_raw = tokens[idx]
        path_raw = tokens[idx + 1]
        if not meta_raw.startswith(b":") or not path_raw:
            raise ValueError("Malformed NUL-delimited git diff --raw entry")
        meta_parts = meta_raw[1:].decode("ascii", errors="strict").split()
        if len(meta_parts) < 5:
            raise ValueError("Unexpected git diff --raw metadata fields")
        old_mode, new_mode = meta_parts[0], meta_parts[1]
        path = path_raw.decode("utf-8", errors="replace")
        paths.append(path)
        if old_mode == _GITLINK_MODE or new_mode == _GITLINK_MODE:
            submodules.add(path)

    return paths, submodules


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
                "diff",
                "--raw",
                "-z",
                "--no-renames",
                "--no-relative",
                "--ignore-submodules=none",
                resolved_base,
                resolved_head,
            ],
            cwd=cwd,
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _fail_closed(f"git_diff_error: {exc}")

    if diff_proc.returncode != 0:
        stderr_text = diff_proc.stderr.decode("utf-8", errors="replace")
        detail = _single_line(stderr_text) or f"exit {diff_proc.returncode}"
        return _fail_closed(f"git_diff_failed: {detail}")

    try:
        changed_paths, submodule_paths = parse_git_raw_nul_diff(diff_proc.stdout)
    except ValueError as exc:
        return _fail_closed(f"git_diff_parse_failed: {exc}")

    return classify_changed_paths(
        changed_paths,
        from_git=True,
        submodule_paths=submodule_paths,
    )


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
