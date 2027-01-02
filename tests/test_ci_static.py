"""Independent static checks and an exact PR diff even on shallow checkouts."""
import json
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest

from scripts import ci_static, generate_contracts
from scripts.check_changed_python_lint import changed_diff_range, main, parse_added_lines


def test_all_checks_are_required_and_all_failures_reported(capsys):
    commands = ci_static.checks("pull_request")
    assert set(commands) == {"Tenancy", "TypeScript", "Contracts", "Python lint", "Web permissions",
                             "Web save base", "Migration head", "Changed Python lines"}
    # Slowest checks must be scheduled first (LPT) so they start immediately on a 4-core runner.
    assert list(commands)[:3] == ["TypeScript", "Contracts", "Tenancy"]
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
    monkeypatch.setattr(generate_contracts, "render_agent_tools", lambda: {})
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


def test_render_agent_tools_runs_in_process_and_matches_committed_contract(monkeypatch):
    def fail_subprocess(*args, **kwargs):
        raise AssertionError("render_agent_tools must not spawn a second interpreter")

    monkeypatch.setattr(subprocess, "check_output", fail_subprocess)
    monkeypatch.setattr(subprocess, "run", fail_subprocess)
    tools = generate_contracts.render_agent_tools()
    committed = json.loads((generate_contracts.ROOT / "packages/contracts/agent-tools.json").read_text(encoding="utf-8"))
    assert tools == committed


@pytest.fixture
def git(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")

    def run(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    run("init", "-q", "-b", "main", "origin")
    monkeypatch.chdir("origin")
    return run


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_shallow_merge_uses_the_original_base_and_all_changed_files(git, depth, monkeypatch):
    git("commit", "-qm", "common", "--allow-empty")
    common = git("rev-parse", "HEAD")
    git("switch", "-qc", "topic")
    for i in range(301):
        Path(f"{i}.py").write_text("value = 1\n")
    git("add", ".")
    git("commit", "-qm", "topic")
    head = git("rev-parse", "HEAD")
    git("switch", "-q", "main")
    Path("upstream.py").write_text("def legacy(a=[]): pass\n")
    git("add", ".")
    git("commit", "-qm", "advance")
    base = git("rev-parse", "HEAD")
    git("merge", "-q", "--no-ff", "topic", "-m", "merge")
    merge = git("rev-parse", "HEAD")
    git("clone", "-q", "--depth", str(depth), Path.cwd().as_uri(), "../copy")
    monkeypatch.chdir("../copy")
    if depth > 1:
        # The fork's branch and event base need not be available from a remote.
        git("remote", "remove", "origin")
    for event_base in (common, base):
        selected = changed_diff_range(event_base, head)
        assert selected == (base, merge)
        added = parse_added_lines(git("diff", "--unified=0", *selected))
        assert added == {f"{i}.py": {1} for i in range(301)}
    assert changed_diff_range(base, merge) == (base, merge)


def test_synced_fork_lints_merge_resolution_at_the_checked_out_line(git, monkeypatch, capsys):
    target = Path("candidate.py")
    target.write_text("version = 0\n")
    git("add", ".")
    git("commit", "-qm", "common")
    stale = git("rev-parse", "HEAD")
    git("clone", "-q", ".", "../fork")
    Path("../fork/topic.py").write_text("value = 1\n")
    git("-C", "../fork", "add", ".")
    git("-C", "../fork", "commit", "-qm", "topic")
    Path("legacy.py").write_text("def legacy(a=[]): pass\n")
    git("add", "legacy.py")
    git("commit", "-qm", "advance")
    git("-C", "../fork", "pull", "-q", "--no-rebase", "--no-edit", "origin", "main")
    Path("../fork/candidate.py").write_text("version = 1\n")
    git("-C", "../fork", "commit", "-qam", "fork edit")
    head = git("-C", "../fork", "rev-parse", "HEAD")
    git("fetch", "-q", "../fork", "main")
    target.write_text("version = 2\n")
    git("commit", "-qam", "base moved again")
    base = git("rev-parse", "HEAD")
    conflict = subprocess.run(["git", "merge", "--no-ff", head], capture_output=True, text=True)
    assert conflict.returncode == 1 and "CONFLICT" in conflict.stdout
    target.write_text("version = 3\n\ndef broken(items=[]):\n    return items\n")
    git("commit", "-qam", "resolve")
    merge = git("rev-parse", "HEAD")
    monkeypatch.setenv("HEAD_SHA", head)
    monkeypatch.setenv("BASE_SHA", stale)
    assert main() == 1
    output = capsys.readouterr().out
    assert "legacy.py" not in output
    findings = json.loads(output[output.index("["):])
    assert [(Path(f["filename"]).name, f["location"]["row"], f["code"]) for f in findings] == [
        ("candidate.py", 3, "B006")
    ]
    assert changed_diff_range(stale, head) == changed_diff_range(base, head) == (base, merge)
    with pytest.raises(SystemExit, match="HEAD_SHA"):
        changed_diff_range(stale, base)
    octopus = git("commit-tree", "HEAD^{tree}", "-p", base, "-p", head, "-p", stale, "-m", "octopus")
    git("switch", "-q", "--detach", octopus)
    with pytest.raises(SystemExit, match="HEAD_SHA"):
        changed_diff_range(stale, head)


def test_local_head_uses_a_verified_merge_base_and_rejects_incomplete_history(git, monkeypatch):
    git("commit", "-qm", "common", "--allow-empty")
    common = git("rev-parse", "HEAD")
    git("switch", "-qc", "topic")
    Path("topic.py").write_text("def broken(items=[]):\n    return items\n")
    git("add", ".")
    git("commit", "-qm", "topic")
    head = git("rev-parse", "HEAD")
    git("switch", "-q", "main")
    git("commit", "-qm", "advance", "--allow-empty")
    base = git("rev-parse", "HEAD")
    git("switch", "-q", "topic")
    assert changed_diff_range(base, head) == (common, head)
    monkeypatch.setenv("HEAD_SHA", head)
    monkeypatch.setenv("BASE_SHA", base)
    assert main() == 1
    with pytest.raises(SystemExit, match="HEAD_SHA"):
        changed_diff_range(common, base)
    git("clone", "-q", "--depth=1", "--no-single-branch", Path.cwd().as_uri(), "../copy")
    monkeypatch.chdir("../copy")
    with pytest.raises(SystemExit, match="BASE_SHA"):
        changed_diff_range(base, head)
