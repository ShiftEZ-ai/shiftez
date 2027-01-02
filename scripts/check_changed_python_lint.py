from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from collections.abc import Mapping


def parse_added_lines(diff: str) -> dict[str, set[int]]:
    added_lines: dict[str, set[int]] = {}
    current_file: str | None = None
    in_file_header = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current_file = None
            in_file_header = False
        elif line.startswith("--- "):
            in_file_header = True
        elif line.startswith("+++ ") and in_file_header:
            in_file_header = False
            target = line[4:]
            if target == "/dev/null":
                current_file = None
                continue
            if not target.startswith("b/"):
                raise ValueError(f"Malformed git diff path: {line}")
            current_file = target[2:]
            added_lines.setdefault(current_file, set())
        elif line.startswith("@@ "):
            if current_file is None:
                raise ValueError("Malformed git diff: hunk before file header")
            match = re.search(r" \+(\d+)(?:,(\d+))? ", line)
            if match is None:
                raise ValueError(f"Malformed git diff hunk: {line}")
            start = int(match.group(1))
            count = int(match.group(2) or "1")
            added_lines[current_file].update(range(start, start + count))
    return {path: rows for path, rows in added_lines.items() if rows}


def filter_added_line_findings(
    findings: list[Mapping[str, object]],
    added_lines: Mapping[str, set[int]],
    root: Path,
) -> list[Mapping[str, object]]:
    resolved_root = root.resolve()
    filtered: list[Mapping[str, object]] = []
    for finding in findings:
        filename = Path(str(finding["filename"]))
        try:
            relative_filename = filename.resolve().relative_to(resolved_root).as_posix()
        except ValueError:
            relative_filename = filename.as_posix()
        location = finding["location"]
        if not isinstance(location, Mapping):
            raise ValueError("Ruff finding has no location")
        row = location["row"]
        if relative_filename in added_lines and row in added_lines[relative_filename]:
            filtered.append(finding)
    return filtered


def changed_diff_range(base: str, head: str) -> tuple[str, str]:
    """Compare the tree Ruff reads with the target of the actual merge."""
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], text=True).strip()

    checkout, *parents = git("rev-list", "--parents", "-1", "HEAD").split()
    if checkout != head:
        if not parents and git("rev-parse", "--is-shallow-repository") == "true":
            # A depth-one clone hides even the merge's immediate parents.
            subprocess.run(["git", "fetch", "--no-tags", "--depth=2", "origin", checkout],
                           check=True, timeout=120)
            parents = git("rev-list", "--parents", "-1", checkout).split()[1:]
        if len(parents) != 2 or parents[1] != head:
            raise SystemExit("Expected HEAD_SHA or a two-parent merge with HEAD_SHA as its second parent")
        return parents[0], checkout

    # Local feature checkout. A shallow boundary on either exclusive arm
    # can hide a nearer common ancestor. Never guess which merge parent to use.
    message = "Cannot verify a unique merge base for BASE_SHA and HEAD_SHA. Fetch their full history."
    try:
        bases = git("merge-base", "--all", base, head).split()
        shallow = Path(git("rev-parse", "--git-path", "shallow"))
        if bases != [base] and shallow.is_file():
            exclusive = git("rev-list", f"{base}...{head}").splitlines()
            if set(shallow.read_text().splitlines()).intersection(exclusive):
                raise SystemExit(message)
    except subprocess.CalledProcessError as error:
        raise SystemExit(message) from error
    if len(bases) != 1:
        raise SystemExit(message)
    return bases[0], head


def main() -> int:
    root = Path.cwd()
    base = os.environ["BASE_SHA"]
    head = os.environ["HEAD_SHA"]
    left, right = changed_diff_range(base, head)
    diff = subprocess.run(
        [
            "git",
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-color",
            "--unified=0",
            "--diff-filter=ACMR",
            left,
            right,
            "--",
            "*.py",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    added_lines = parse_added_lines(diff)
    files = sorted(added_lines)
    if not files:
        print("No changed Python files")
        return 0
    print("Linting added lines in changed Python files:")
    print("\n".join(files))
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--select",
            "E,B,UP,S",
            # --select explicitly enables E501, so carry the repository-wide
            # formatting decision into this added-line invocation as well.
            "--ignore",
            "E501",
            "--output-format",
            "json",
            "--force-exclude",
            "--",
            *files,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode not in (0, 1):
        sys.stderr.write(result.stderr)
        return result.returncode
    findings = json.loads(result.stdout or "[]")
    new_findings = filter_added_line_findings(findings, added_lines, root)
    if new_findings:
        print(json.dumps(new_findings, indent=2))
        return 1
    print("No broader lint violations on added lines")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
