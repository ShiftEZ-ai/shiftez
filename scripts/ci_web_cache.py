"""Bind the CI build cache to the complete toolchain and verify every output before reuse."""
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

from scripts.compiled_client import COMPILED, ROOT, source_key, stamped

OUTPUTS = ("apps/web/dist", COMPILED)
RECEIPT = ".run/web-client.sha256"


def build_key(root=ROOT):
    # npm ci verifies compiler and bundler tarballs against this same lock on every miss.
    packages = json.loads((root / "package-lock.json").read_bytes())["packages"]
    compiler = packages["node_modules/typescript"]
    runtime = [source_key(root), compiler["version"], compiler["integrity"],
               subprocess.check_output(["node", "--version"], text=True).strip(),
               subprocess.check_output(["npm", "--version"], text=True).strip(),
               sys.version, platform.system(), platform.machine(), platform.freedesktop_os_release()]
    return hashlib.sha256(json.dumps(runtime, sort_keys=True).encode()).hexdigest()


def receipt(key, root=ROOT):
    digest = hashlib.sha256(key.encode())
    if not stamped(source_key(root), root):
        raise ValueError("Missing or stale source stamp")
    if not (root / OUTPUTS[0] / "index.html").is_file() or not (root / COMPILED / "app.js").is_file():
        raise ValueError("Missing entry point")
    for name in OUTPUTS:
        folder = root / name
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError("Missing output directory")
        for path in sorted(folder.rglob("*")):
            if path.is_symlink():
                raise ValueError("Unexpected symlink")
            if path.is_dir():
                continue
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def reusable(key, exact, root=ROOT):
    try:
        if exact and (root / RECEIPT).read_text() == receipt(key, root):
            return True
    except (OSError, ValueError) as error:
        print(f"Rebuilding web client ({type(error).__name__})")
    # Even interrupted restores must leave no inputs for the incremental compiler.
    for name in (*OUTPUTS, RECEIPT):
        path = root / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    return False


def main():
    action, = sys.argv[1:]
    key = build_key()
    if action == "seal":
        (ROOT / RECEIPT).write_text(receipt(key))
        return
    if action == "key":
        result = f"key=web-client-{key}"
    elif action == "check":
        hit = reusable(key, os.environ["EXACT_HIT"] == "true")
        if hit:
            # Preserve the same pre-upload module preparation performed by the cold build.
            subprocess.run([sys.executable, "scripts/compiled_client.py"], check=True)
        result = f"reuse={str(hit).lower()}"
    else:
        raise SystemExit("Expected key, check or seal")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        print(result, file=output)


if __name__ == "__main__":
    main()
