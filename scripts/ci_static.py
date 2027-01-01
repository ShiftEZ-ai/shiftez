"""Run independent, read-only checks on the same four-core runner. Report each failure as it finishes."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import subprocess
import sys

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
    v2 = ["npm", "--prefix", "apps/web-v2"]
    commands = {
        "Tenancy": [python, "scripts/check_tenancy.py"],
        "TypeScript": ["npm", "run", "typecheck"],
        "V2 TypeScript": [*v2, "run", "typecheck"],
        "V2 Vitest": [*v2, "test"],
        "V2 guards": [*v2, "run", "check:guards"],
        "Contracts": [python, "scripts/generate_contracts.py", "--check-exact"],
        "Python lint": [python, "-m", "ruff", "check", "."],
        "Web permissions": [python, "scripts/check_web_permission_literals.py"],
        "Web save base": [python, "scripts/check_web_save_base.py"],
        "Migration head": [python, "-c", MIGRATIONS],
    }
    if event == "pull_request":
        commands["Changed Python lines"] = [python, "scripts/check_changed_python_lint.py"]
    return commands


def run(commands):
    passed = set()
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {pool.submit(subprocess.run, command, check=True): name for name, command in commands.items()}
        for job in as_completed(jobs):
            name = jobs[job]
            try:
                job.result()
            except (OSError, subprocess.CalledProcessError) as error:
                print(f"::error::{name} failed ({error})", flush=True)
            else:
                print(f"{name} passed", flush=True)
                passed.add(name)
    return bool(commands) and passed == commands.keys()


if __name__ == "__main__":
    raise SystemExit(0 if run(checks(os.environ["GITHUB_EVENT_NAME"])) else 1)
