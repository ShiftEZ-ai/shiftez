"""TEMPORARY, removed before review: the full tool on a quiet runner, same commit twice, words only."""
import json, os, subprocess, sys, time, warnings
from pathlib import Path
import pytest
from scripts import route_screens as tool
pytestmark = pytest.mark.browser
ROOT = Path(__file__).resolve().parents[1]


def evidence(tmp_path, group, only):
    out, started, lines = tmp_path / "out", time.monotonic(), []
    done = subprocess.run([sys.executable, "scripts/route_screens.py", "against", "HEAD", "--out", str(out), "--workers", "3", "--no-images",
                           "--only", only], cwd=ROOT, capture_output=True, text=True)
    lines.append(f"exit {done.returncode} seconds {time.monotonic() - started:.0f} report {(out / 'report.html').stat().st_size if (out / 'report.html').exists() else None}")
    lines += [f"tool {line[:1500]}" for line in (done.stdout + done.stderr).splitlines() if not line.startswith('{"ts"')
              and any(word in line for word in ("pictures", "passed", "failed", "FAILED"))]
    if (out / "head").exists():
        rows, new, after, missing = tool.compared(out / "base", out / "head")
        registered = sorted({name for path in (out / "head").glob("*.json") for name in json.loads(path.read_text())["registered"]})
        lines.append(f"compared {len(rows)} changed {sum(bool(row['share']) for row in rows)} new {len(new)} registered {len(registered)} {' '.join(registered)}")
        lines += [f"changed {row['key']} {row['theme']} {row['share']}" for row in rows if row["share"]]
        lines += [f"new {key} {finding}" for key, finding in new]
        faults = {}
        for key, row in sorted(after.items()):
            lines.append(" ".join(map(str, ("row", *key, row["role"], len(row["images"]), row.get("usable_ms"), row.get("requests"), row.get("bytes"), row["reason"]))))
            for f in row["findings"]:
                faults.setdefault((f["kind"], f.get("where", ""), f["detail"][:220].replace("\n", " ")), []).append(f"{key[0]}/{key[1][0]}/{key[2][0]}")
        lines += [f"fault {kind} | {where} | {detail} | {len(places)} {' '.join(places[:8])}" for (kind, where, detail), places in sorted(faults.items())]
    else:
        lines.append("tail " + (done.stdout[-1500:] + done.stderr[-2500:]).replace("\n", " // "))
    warnings.warn("\n" + "\n".join(f"EVIDENCE {group} {line}" for line in lines))


def test_configuration(tmp_path):
    evidence(tmp_path, "A", "configuration")


def test_schedule(tmp_path):
    evidence(tmp_path, "B", "schedule,home,rules")


def test_people(tmp_path):
    evidence(tmp_path, "C", "people,programmes,requests,inbox,feedback")
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_timing_guard.py", "tests/test_wait_triggers.py",
                           "tests/test_route_handlers.py", "tests/test_route_json.py", "tests/test_clock_guard.py", "tests/test_collection_markers.py",
                           "tests/test_no_control_characters.py", "tests/test_web_ssot_guards.py", "tests/test_ci_select_tests.py", "tests/test_ci_shard_tests.py",
                           "tests/test_postgres_markers.py", "tests/test_build_web.py", "tests/test_compiled_client.py", "tests/test_data_safety.py",
                           "-m", "not (browser or postgres)"], cwd=ROOT, capture_output=True, text=True)
    warnings.warn("\nEVIDENCE guards exit " + str(done.returncode) + " " + done.stdout[-1500:].replace("\n", " // "))


def test_rest(tmp_path):
    evidence(tmp_path, "D", "insights,access,system,sign-in,invite,password,link-,agent")
