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
    merge_parent = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD^2"],
        check=False,
        capture_output=True,
        text=True,
    )
    if merge_parent.returncode == 0:
        return ("HEAD^1", "HEAD")
    return (f"{base}...{head}", "")


def main() -> int:
    root = Path.cwd()
    base = os.environ["BASE_SHA"]
    head = os.environ["HEAD_SHA"]
    left, right = changed_diff_range(base, head)
    diff_range = [left] if not right else [left, right]
    diff = subprocess.run(
        [
            "git",
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-color",
            "--unified=0",
            "--diff-filter=ACMR",
            *diff_range,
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
