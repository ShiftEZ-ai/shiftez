#!/usr/bin/env python3
from pathlib import Path
import argparse
import json
import shutil
import subprocess
import sys
from check_web_import_cycles import findings as import_cycles
from preload_web import add_preloads

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/web"
# Compiled per-module JS files, their per-file incremental manifest and complete.sha256 stay together here so every
# build can empty dist while reusing unchanged modules. Options stay in tsconfig.json (shared with typecheck/image).
CACHE = ROOT / ".run/web-build"
MODULES = CACHE / "modules"


parser = argparse.ArgumentParser(description="Build apps/web/dist with the pinned TypeScript compiler and bundler.")
parser.add_argument("--skip-contracts", action="store_true",
                    help="skip generate_contracts.py --check; CI shards rely on the required Static checks job")
if not parser.parse_args().skip_contracts:
    subprocess.run([sys.executable, str(ROOT / "scripts/generate_contracts.py"), "--check"], cwd=ROOT, check=True)
compiler_pkg = ROOT / "node_modules/typescript/package.json"
node = shutil.which("node")
if not node or not compiler_pkg.exists():
    raise SystemExit("TypeScript compiler not found. Run npm ci in a connected environment.")
pinned = json.loads((ROOT / "package-lock.json").read_text(encoding="utf-8"))["packages"]["node_modules/typescript"]["version"]
installed = json.loads(compiler_pkg.read_text(encoding="utf-8")).get("version", "")
if installed != pinned:
    raise SystemExit("Pinned TypeScript " + pinned + " is required, found: Version " + installed)
if (WEB / "dist").exists():
    shutil.rmtree(WEB / "dist")
subprocess.run(
    [node, str(ROOT / "scripts/transpile_web.mjs"), str(WEB / "tsconfig.json"), str(CACHE), "--ts-version", pinned],
    cwd=ROOT, check=True,
)
if cycles := import_cycles(MODULES):
    raise SystemExit("Web import-cycle check failed:\n" + "\n".join(cycles))
shutil.copytree(WEB / "public", WEB / "dist")
subprocess.run([node, str(ROOT / "scripts/bundle_web.mjs"), "--module-files", str(MODULES), str(WEB / "dist")],
               cwd=ROOT, check=True)
add_preloads(WEB / "dist")
print("Frontend built to apps/web/dist; no runtime CDN or npm dependency")
