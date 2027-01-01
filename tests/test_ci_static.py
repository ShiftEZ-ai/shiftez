"""Independent static checks and an exact PR diff even on shallow checkouts."""
import os
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest

from scripts import ci_static, generate_contracts
from scripts.check_changed_python_lint import changed_diff_range, parse_added_lines


def test_all_checks_are_required_and_all_failures_reported(capsys):
    commands = ci_static.checks("pull_request")
    assert set(commands) == {"Tenancy", "TypeScript", "Contracts", "Python lint", "Web permissions",
                             "Web save base", "Migration head", "Changed Python lines",
                             "V2 TypeScript", "V2 guards", "V2 Vitest"}
    assert not ci_static.run({})
    assert not ci_static.run({
        "failure": [sys.executable, "-c", "raise SystemExit(1)"],
        "crash": [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"],
        "missing": ["missing-static-check"],
        "healthy": [sys.executable, "-c", "pass"],
    })
    out = capsys.readouterr().out
    assert "healthy passed" in out
    for name in ("failure", "crash", "missing"):
        assert f"::error::{name} failed" in out


def test_failure_is_visible_before_a_slow_sibling_finishes(monkeypatch):
    reported = Event()

    def execute(command, check):
        if command == "bad":
            raise subprocess.CalledProcessError(1, command)
        assert reported.wait(timeout=5)

    monkeypatch.setattr(subprocess, "run", execute)
    monkeypatch.setattr(ci_static, "print", lambda line, **kw: reported.set() if line.startswith("::error::") else None,
                        raising=False)
    assert not ci_static.run({"broken": "bad", "slow": "good"})


@pytest.mark.parametrize("path", ["apps/web/src/generated.ts", "apps/web/src/generated_tables.ts",
                                  "packages/contracts/public-schemas.json", "packages/contracts/agent-tools.json"])
def test_exact_comparison_never_rewrites_even_json_whitespace(path, monkeypatch, tmp_path):
    monkeypatch.setattr(generate_contracts, "ROOT", tmp_path)
    monkeypatch.setattr(generate_contracts, "render", lambda: ("contract", {}))
    monkeypatch.setattr(generate_contracts, "render_tables", lambda: "table")
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kw: b"{}")
    monkeypatch.setattr(sys, "argv", ["generate_contracts.py"])
    (tmp_path / "apps/web/src").mkdir(parents=True)
    (tmp_path / "packages/contracts").mkdir(parents=True)
    generate_contracts.main()
    sys.argv.append("--check-exact")
    generate_contracts.main()
    file = tmp_path / path
    stale = file.read_bytes() + b" "
    file.write_bytes(stale)
    with pytest.raises(SystemExit, match=path):
        generate_contracts.main()
    assert file.read_bytes() == stale


@pytest.mark.parametrize("depth", [1, 3])
def test_shallow_merge_uses_the_original_base_and_all_changed_files(tmp_path, monkeypatch, depth):
    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "-q", "-b", "main", "origin")
    os.chdir("origin")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("commit", "-qm", "common", "--allow-empty")
    git("switch", "-qc", "topic")
    for i in range(301):
        Path(f"{i}.py").write_text("value = 1\n")
    git("add", ".")
    git("commit", "-qm", "topic")
    head = git("rev-parse", "HEAD")
    git("switch", "-q", "main")
    git("commit", "-qm", "advance", "--allow-empty")
    base = git("rev-parse", "HEAD")
    git("merge", "-q", "--no-ff", "topic", "-m", "merge")
    merge = git("rev-parse", "HEAD")
    git("clone", "-q", "--depth", str(depth), Path.cwd().as_uri(), "../copy")
    os.chdir("../copy")
    assert changed_diff_range(base, head) == (f"{base}...{head}", "")
    assert changed_diff_range(base, merge) == (base, merge)
    assert len(parse_added_lines(git("diff", "--unified=0", f"{base}...{head}"))) == 301
