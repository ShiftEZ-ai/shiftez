"""TEMPORARY, removed before review: the full tool on a quiet runner, same commit twice, words only."""
import json, os, subprocess, sys, time
from collections import defaultdict
from pathlib import Path
import pytest
from scripts import route_screens as tool
pytestmark = pytest.mark.browser


def test_full_run(tmp_path, capsys):
    root = Path(__file__).resolve().parents[1]
    subprocess.run(["npm", "pack", "axe-core@4.14.1"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["tar", "xzf", "axe-core-4.14.1.tgz"], cwd=tmp_path, check=True)
    out = tmp_path / "out"
    started = time.monotonic()
    done = subprocess.run([sys.executable, "scripts/route_screens.py", "against", "HEAD", "--out", str(out), "--workers", "4", "--no-images"],
                          cwd=root, env={**os.environ, "ROUTE_SCREENS_AXE": str(tmp_path / "package/axe.min.js")}, capture_output=True, text=True)
    with capsys.disabled():
        print("\nEVIDENCE exit", done.returncode, "seconds", round(time.monotonic() - started))
        for line in (done.stdout + done.stderr).splitlines():
            if not line.startswith("{\"ts\"") and ("pictures" in line or "Neither" in line or "passed" in line or "failed" in line or line.startswith("{")):
                print("EVIDENCE tool", line[:3000])
        if not (out / "head").exists():
            print("EVIDENCE tail", done.stdout[-3000:], done.stderr[-3000:]); return
        rows, new, after, missing = tool.compared(out / "base", out / "head")
        for row in rows:
            if row["share"]:
                print("EVIDENCE changed", row["key"], row["theme"], row["share"])
        faults = defaultdict(list)
        for key, row in sorted(after.items()):
            print("EVIDENCE row", *key, row["role"], len(row["images"]), row.get("usable_ms"), row.get("requests"), row.get("bytes"), row["reason"])
            for f in row["findings"]:
                faults[f["kind"], f.get("where", ""), f["detail"][:200].replace("\n", " ")].append(key[0] + "/" + key[1][0] + "/" + key[2][0])
        for (kind, where, detail), places in sorted(faults.items()):
            print("EVIDENCE fault", kind, "|", where, "|", detail, "|", len(places), " ".join(places[:6]))
