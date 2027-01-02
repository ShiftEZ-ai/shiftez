"""Run independent, read-only checks on the same four-core runner. Report each failure as it finishes."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import subprocess
import sys
import time

MIGRATIONS = """
from alembic.config import Config
from alembic.script import ScriptDirectory
heads = ScriptDirectory.from_config(Config("alembic.ini")).get_heads()
if len(heads) != 1:
    raise SystemExit(f"Expected 1 migration head, found {heads}")
print(f"Migration head: {heads[0]}")
"""


def checks(event):
    python = sys.executable
    # Longest-processing-time first so the slowest checks always start at t=0 on a 4-core runner.
    commands = {
        "TypeScript": ["npm", "run", "typecheck"],
        "Contracts": [python, "scripts/generate_contracts.py", "--check-exact"],
        "Tenancy": [python, "scripts/check_tenancy.py"],
        "Web permissions": [python, "scripts/check_web_permission_literals.py"],
        "Python lint": [python, "-m", "ruff", "check", "."],
        "Migration head": [python, "-c", MIGRATIONS],
        "Web save base": [python, "scripts/check_web_save_base.py"],
    }
    if event == "pull_request":
        commands["Changed Python lines"] = [python, "scripts/check_changed_python_lint.py"]
    return commands


def _run_one(command):
    started = time.perf_counter()
    try:
        subprocess.run(command, check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        return error, time.perf_counter() - started
    return None, time.perf_counter() - started


def run(commands):
    if not commands:
        return False
    passed = set()
    max_workers = max(1, min(len(commands), int(os.environ.get("CI_STATIC_MAX_WORKERS", "4"))))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        jobs = {pool.submit(_run_one, command): name for name, command in commands.items()}
        for job in as_completed(jobs):
            name = jobs[job]
            error, elapsed = job.result()
            if error is not None:
                print(f"::error::{name} failed ({error}) after {elapsed:.1f}s", flush=True)
            else:
                print(f"{name} passed ({elapsed:.1f}s)", flush=True)
                passed.add(name)
    return passed == commands.keys()


if __name__ == "__main__":
    # Avoid oversubscribing a 4-core runner when Tenancy runs alongside TypeScript and Contracts.
    os.environ.setdefault("CI_TENANCY_WORKERS", "2")
    raise SystemExit(0 if run(checks(os.environ["GITHUB_EVENT_NAME"])) else 1)
