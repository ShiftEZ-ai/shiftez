#!/usr/bin/env python3
from pathlib import Path
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from check_web_import_cycles import findings as import_cycles
from preload_web import add_preloads

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/web"
# tsc skips the modules its build info calls current without looking whether they exist, and every build empties dist.
# So the build info and the modules it describes stay together here, and dist gets the bundle. The options are passed below,
# not set in tsconfig.json: the typecheck, the image and compiled_client.py use that file with other outputs.
CACHE = ROOT / ".run/web-build"
MODULES, BUILD_INFO, COMPLETE = CACHE / "modules", CACHE / "tsconfig.tsbuildinfo", CACHE / "complete.sha256"


def cache_state(version: str) -> str:
    """The compiler, its settings and every cached file, as the last successful compile left them."""
    digest = hashlib.sha256(version.encode() + b"\0" + (WEB / "tsconfig.json").read_bytes())
    for path in sorted(p for p in CACHE.rglob("*") if p.is_file() and p != COMPLETE):
        digest.update(b"\0" + path.relative_to(CACHE).as_posix().encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def cache_usable(version: str) -> bool:
    """False after a failed, interrupted or damaged build, and once a source is gone: tsc never removes its module."""
    return (COMPLETE.is_file() and COMPLETE.read_bytes() == cache_state(version).encode()
            and all((WEB / "src" / path.relative_to(MODULES)).with_suffix(".ts").is_file()
                    for path in MODULES.rglob("*.js")))


parser = argparse.ArgumentParser(description="Build apps/web/dist with the pinned TypeScript compiler and bundler.")
parser.add_argument("--skip-contracts", action="store_true",
                    help="skip generate_contracts.py --check; CI shards rely on the required Static checks job")
if not parser.parse_args().skip_contracts:
    subprocess.run([sys.executable, str(ROOT / "scripts/generate_contracts.py"), "--check"], cwd=ROOT, check=True)
compiler = ROOT / "node_modules/typescript/bin/tsc"
node = shutil.which("node")
if not node or not compiler.exists():
    raise SystemExit("TypeScript compiler not found. Run npm ci in a connected environment.")
executable = [node, str(compiler)]
version = subprocess.check_output([*executable, "--version"], text=True).strip()
pinned = json.loads((ROOT / 'package-lock.json').read_text(encoding='utf-8'))['packages']['node_modules/typescript']['version']
if version != "Version " + pinned:
    raise SystemExit("Pinned TypeScript " + pinned + " is required, found: " + version)
if (WEB / "dist").exists(): shutil.rmtree(WEB / "dist")
if CACHE.exists() and not cache_usable(version): shutil.rmtree(CACHE)
subprocess.run([*executable, "-p", str(WEB / "tsconfig.json"), "--incremental", "--tsBuildInfoFile", str(BUILD_INFO),
                "--outDir", str(MODULES)], cwd=ROOT, check=True)
COMPLETE.write_text(cache_state(version), encoding="utf-8")
if cycles := import_cycles(MODULES):
    raise SystemExit("Web import-cycle check failed:\n" + "\n".join(cycles))
shutil.copytree(WEB / "public", WEB / "dist")
subprocess.run([node, str(ROOT / "scripts/bundle_web.mjs"), "--module-files", str(MODULES), str(WEB / "dist")],
               cwd=ROOT, check=True)
add_preloads(WEB / "dist")
print("Frontend built to apps/web/dist; no runtime CDN or npm dependency")
