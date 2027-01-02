import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_npm_contracts_writes_both_clients_and_check_rejects_drift(tmp_path):
    shutil.copy2(ROOT / "package.json", tmp_path)
    compiler = tmp_path / "node_modules/typescript/bin/tsc"
    compiler.parent.mkdir(parents=True)
    compiler.write_text(
        "require('node:fs').writeFileSync('typechecked', '')", encoding="utf-8"
    )
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    # Exercise the real npm entry points without importing the API or compiling the app.
    outputs = [
        scripts / "generate_contracts.ts",
        scripts / "generate_web_v2_contracts.ts",
    ]
    for output in outputs:
        output.with_suffix(".py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "output = Path(__file__).with_suffix('.ts')\n"
            "if sys.argv[1:] == ['--check']:\n"
            "    sys.exit(output.read_text() != 'current')\n"
            "output.write_text('current')\n", encoding="utf-8")

    def run(script):
        return subprocess.run(
            ["npm", "run", script], cwd=tmp_path,
            capture_output=True, text=True, timeout=15,
        )

    result = run("contracts")
    assert result.returncode == 0, result.stdout + result.stderr
    for output in outputs:
        assert output.read_text() == "current"
    result = run("check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "typechecked").is_file()
    for output in outputs:
        output.write_text("stale")
        assert run("check").returncode == 1, output
        assert output.read_text() == "stale"
        output.write_text("current")


def stand_in_build(tmp_path, cycles=()):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(ROOT / "scripts/build_web.py", scripts)
    (scripts / "check_web_import_cycles.py").write_text(
        f"def findings(assets):\n    assert assets.name == 'modules'\n    return {list(cycles)!r}\n", encoding="utf-8")
    (scripts / "preload_web.py").write_text(
        "def add_preloads(dist):\n    (dist / 'preloaded').write_text('yes')\n", encoding="utf-8")
    (scripts / "generate_contracts.py").write_text(
        "import sys\nfrom pathlib import Path\nassert sys.argv[1:] == ['--check']\nPath('contracts-checked').touch()\n",
        encoding="utf-8")
    (tmp_path / "package-lock.json").write_text(
        json.dumps({"packages": {"node_modules/typescript": {"version": "9.9.9"}}}), encoding="utf-8")
    compiler_pkg = tmp_path / "node_modules/typescript/package.json"
    compiler_pkg.parent.mkdir(parents=True)
    compiler_pkg.write_text(json.dumps({"version": "9.9.9"}), encoding="utf-8")
    (tmp_path / "apps/web/public").mkdir(parents=True)
    (tmp_path / "apps/web/public/index.html").write_text("<!doctype html>\n", encoding="utf-8")
    (tmp_path / "apps/web/tsconfig.json").write_text("{}", encoding="utf-8")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    node = stubs / "node"
    # A stand-in node: create the output folder for transpiler/bundler calls.
    node.write_text('#!/bin/sh\ncase "$1" in\n'
                    '  *transpile_web.mjs) mkdir -p "$3/modules" ;;\n'
                    '  *) for out; do :; done; mkdir -p "$out" ;;\n'
                    'esac\n', encoding="utf-8")
    node.chmod(0o755)
    return {**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"}


@pytest.mark.parametrize("skip", [False, True])
def test_build_web_runs_the_contract_check_unless_ci_skips_it(tmp_path, skip):
    env = stand_in_build(tmp_path)
    result = subprocess.run([sys.executable, "scripts/build_web.py", *(["--skip-contracts"] if skip else [])],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "contracts-checked").exists() is not skip
    assert (tmp_path / "apps/web/dist/index.html").read_text(encoding="utf-8") == "<!doctype html>\n"
    assert (tmp_path / "apps/web/dist/preloaded").exists()


def test_build_web_fails_on_a_new_import_cycle_before_preloading(tmp_path):
    env = stand_in_build(tmp_path, ["new import cycle: a, b"])
    result = subprocess.run([sys.executable, "scripts/build_web.py", "--skip-contracts"],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1 and "new import cycle: a, b" in result.stderr
    assert not (tmp_path / "apps/web/dist/preloaded").exists()


def test_the_compiled_client_carries_no_comments_but_the_icons_attribution(client_modules):
    """Comments were a quarter of the compressed client; every build (local, CI, image) reads this one file.
    tsc keeps a "/*!" comment only at the top of a module and with an empty line after it."""
    settings = json.loads((ROOT / "apps/web/tsconfig.json").read_text(encoding="utf-8"))
    assert settings["compilerOptions"]["removeComments"] is True
    first = (client_modules / "icons.js").read_text(encoding="utf-8").splitlines()[0]
    assert first.startswith("/*!") and "Lucide (LICENSE-lucide.txt)" in first


def test_the_licence_texts_the_notices_ask_for_travel_with_the_web_app():
    """Everything under apps/web/public is copied into every build, so into the image too."""
    assets = ROOT / "apps/web/public/assets"
    icons = (assets / "LICENSE-lucide.txt").read_text(encoding="utf-8")
    assert "Lucide Icons and Contributors" in icons and "Cole Bemis" in icons  # ISC, and MIT for those from Feather
    notices = (ROOT / "THIRD-PARTY-NOTICES").read_text(encoding="utf-8")
    for name in ("LICENSE-lucide.txt", "fonts/OFL-Geist.txt"):
        assert (assets / name).is_file() and f"apps/web/public/assets/{name}" in notices


def test_build_web_refuses_unknown_options(tmp_path):
    result = subprocess.run([sys.executable, str(ROOT / "scripts/build_web.py"), "--no-such-option"],
                            cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 2 and "unrecognized arguments" in result.stderr
