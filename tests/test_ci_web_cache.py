"""The build may be reused only with exact inputs and complete, unaltered outputs."""
import json
import subprocess

import pytest

from scripts import ci_web_cache as cache
from scripts.compiled_client import STAMP


@pytest.fixture
def build(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("apps/web/dist/\n.run/\n")
    lock = {"packages": {"node_modules/typescript": {"version": "1", "integrity": "synthetic"}}}
    (tmp_path / "package-lock.json").write_text(json.dumps(lock))
    for path in ("apps/web/dist/index.html", f"{cache.COMPILED}/app.js", f"{cache.COMPILED}/other.js",
                 "apps/web/src/app.ts", "scripts/css_lookup.mjs", "scripts/check_web_import_cycles.py"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("initial")
    original = subprocess.check_output
    versions = {"node": "v22.1", "npm": "10"}
    monkeypatch.setattr(subprocess, "check_output", lambda argv, **kw:
                        versions[argv[0]] if argv[0] in versions else original(argv, **kw))
    monkeypatch.setattr(cache.platform, "freedesktop_os_release", lambda: {"ID": "linux"})
    (tmp_path / "apps/web/dist" / STAMP).write_text(cache.source_key(tmp_path))
    key = cache.build_key(tmp_path)
    (tmp_path / cache.RECEIPT).write_text(cache.receipt(key, tmp_path))
    assert cache.reusable(key, True, tmp_path)
    return tmp_path, key, versions


@pytest.mark.parametrize("change", ["node", "npm", "system", "machine", "scripts/css_lookup.mjs",
                                    "scripts/check_web_import_cycles.py", "apps/web/src/app.ts", "package-lock.json"])
def test_toolchain_or_source_drift_is_a_miss(build, change, monkeypatch):
    root, old, versions = build
    if change in versions:
        versions[change] += ".1"
    elif change in ("system", "machine"):
        monkeypatch.setattr(cache.platform, change, lambda: "different")
    else:
        file = root / change
        file.write_text(file.read_text().replace("synthetic", "different") if change == "package-lock.json" else "new")
    assert cache.build_key(root) != old
    assert not cache.reusable(cache.build_key(root), True, root)


@pytest.mark.parametrize("damage", ["prefix", "stamp", "partial", "symlink", "extra", "receipt", "dist", "module"])
def test_a_partial_restore_or_damaged_file_leaves_nothing_for_the_compiler(build, damage):
    root, key, _ = build
    module = root / cache.COMPILED / "other.js"
    if damage == "stamp":
        (root / "apps/web/dist" / STAMP).write_text("wrong")
    elif damage == "partial":
        module.unlink()
    elif damage == "symlink":
        module.unlink()
        module.symlink_to(module.with_name("app.js"))
    elif damage == "extra":
        module.with_name("extra.js").touch()
    elif damage == "receipt":
        (root / cache.RECEIPT).write_bytes(b"\xff")
    elif damage == "dist":
        (root / "apps/web/dist/index.html").write_text("stale")
    elif damage == "module":
        module.write_text("stale")
    assert not cache.reusable(key, damage != "prefix", root)
    assert not any((root / name).exists() for name in (*cache.OUTPUTS, cache.RECEIPT))
