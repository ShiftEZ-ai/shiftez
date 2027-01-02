"""The web build with the pinned compiler: every rebuild gives the files a build from nothing gives."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {
    "start.ts": "void import('./app.js');\nexport {};\n",
    # Shown is a type here (isolatedModules enforced by tsc --noEmit), so the compiled app.js has no import of shape.js.
    "app.ts": "import { label } from './label.js';\nimport type { Shown } from './shape.js';\n"
              "export type { Shown };\nexport const text: string = label;\n",
    "label.ts": "export const label: string = 'Early';\n",
    "shape.ts": "export interface Shown { text: string }\n",
    "spare.ts": "export const spare = 1;\n",
}


def files(folder):
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


class Checkout:
    def __init__(self, root):
        self.root, self.web, self.cache = root, root / "apps/web", root / ".run/web-build"
        self.dist = self.web / "dist"

    def build(self):
        env = {name: value for name, value in os.environ.items() if name != "ROTA_BUILD_COMMIT"}
        return subprocess.run([sys.executable, "scripts/build_web.py", "--skip-contracts"], cwd=self.root, env=env,
                              capture_output=True, text=True, timeout=120)

    def built(self):
        result = self.build()
        assert result.returncode == 0, result.stdout + result.stderr
        return files(self.dist)

    def built_from_nothing(self):
        """The same sources in a checkout that was never built."""
        fresh = self.root.with_name("fresh")
        shutil.rmtree(fresh, ignore_errors=True)
        shutil.copytree(self.root, fresh, symlinks=True, ignore=shutil.ignore_patterns(".run", "dist", ".git"))
        return Checkout(fresh).built()

    def write(self, name, text):
        (self.web / "src" / name).write_text(text, encoding="utf-8")

    def written(self):
        """When the compiler last wrote each module."""
        return {path.name: path.stat().st_mtime_ns for path in (self.cache / "modules").iterdir()}

    def modules(self):
        """The compiled module names."""
        return {path.name for path in (self.cache / "modules").iterdir()}

    def published(self):
        """The bundle's scripts, without its own folder, and the names of its shared files without their hash."""
        return {re.sub(r"-[0-9A-Z]{8}\.js$", "-*.js", path.name) for path in self.dist.rglob("*.js")}


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "checkout"
    for name in (".gitignore", "package.json", "package-lock.json", "apps/web/tsconfig.json", "scripts/build_web.py",
                 "scripts/transpile_web.mjs", "scripts/bundle_web.mjs", "scripts/css_lookup.mjs",
                 "scripts/preload_web.py", "packages/web_assets.py"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, root / name)
    # The real check pins the real client's import cycles.
    (root / "scripts/check_web_import_cycles.py").write_text("def findings(assets):\n    return []\n", encoding="utf-8")
    (root / "node_modules").symlink_to(ROOT / "node_modules", target_is_directory=True)
    for folder in ("src", "public/assets"):
        (root / "apps/web" / folder).mkdir(parents=True)
    (root / "apps/web/public/index.html").write_text(
        '<!doctype html>\n<script type="module" src="/assets/start.js"></script>\n', encoding="utf-8")
    (root / "apps/web/public/assets/app.css").write_text("body { margin: 0 }\n", encoding="utf-8")
    made = Checkout(root)
    for name, text in SOURCES.items():
        made.write(name, text)
    return made


def test_rebuilds_equal_a_build_from_nothing_and_compile_only_what_changed(checkout):
    first, compiled = checkout.built(), checkout.written()
    assert first == checkout.built_from_nothing()
    assert checkout.modules() == {"app.js", "label.js", "shape.js", "spare.js", "start.js"}
    # The page's script and the app it opens, what they share with the files tests import modules by, and those files. shape.ts exports only a type.
    assert checkout.published() == {"start.js", "app.js", "chunk-*.js", "all-modules.js", "label.js", "spare.js"}

    assert checkout.built() == first
    assert checkout.written() == compiled, "an unchanged rebuild compiles nothing"

    checkout.write("label.ts", SOURCES["label.ts"].replace("Early", "Late"))
    edited = checkout.built()
    assert edited != first and edited == checkout.built_from_nothing()
    # Only the changed source file is re-transpiled; every other module stays untouched.
    rewritten = {name for name, when in checkout.written().items() if when != compiled[name]}
    assert rewritten == {"label.js"}

    # Switching Shown from a type to a runtime class updates app.js when its import/export becomes a value.
    checkout.write("shape.ts", "export class Shown { text = '' }\n")
    checkout.write("app.ts", "import { label } from './label.js';\nimport { Shown } from './shape.js';\n"
                             "export { Shown };\nexport const text: string = label;\n")
    assert checkout.built() == checkout.built_from_nothing()
    assert "shape.js" in (checkout.cache / "modules/app.js").read_text(encoding="utf-8")


def test_a_deleted_dist_is_filled_again_from_kept_build_info(checkout):
    first, compiled = checkout.built(), checkout.written()
    shutil.rmtree(checkout.dist)
    assert (checkout.cache / "manifest.json").is_file()
    assert checkout.built() == first
    assert checkout.written() == compiled


def test_a_deleted_source_leaves_no_module_and_comes_back_with_it(checkout):
    first = checkout.built()
    (checkout.web / "src/spare.ts").unlink()
    without = checkout.built()
    assert "spare.js" not in checkout.modules() and without == checkout.built_from_nothing()
    checkout.write("spare.ts", SOURCES["spare.ts"])
    assert checkout.built() == first


def test_the_image_bundle_has_the_same_app_and_no_file_per_module(checkout):
    """infra/Dockerfile runs the bundler without --module-files: nothing in the image exists only for tests."""
    checkout.write("app.ts", "import { label } from './label.js';\nconsole.log(label);\nvoid import('./spare.js');\n")
    checkout.built()
    image = checkout.root / "image"
    shutil.copytree(checkout.web / "public", image)
    subprocess.run(["node", "scripts/bundle_web.mjs", str(checkout.cache / "modules"), str(image)], cwd=checkout.root,
                   check=True, timeout=120)
    names = {re.sub(r"-[0-9A-Z]{8}", "-*", name) for name in files(image / "assets") if ".js" in name}
    assert {name for name in names if not name.endswith(".br")} == {"start.js", "app.js", "spare-*.js"}
    app = (image / "assets/app.js").read_text(encoding="utf-8")
    assert "Early" in app and re.search(r'import\("\./spare-[0-9A-Z]{8}\.js"\)', app)


def older_compiler(cache):
    path = cache / "manifest.json"
    info = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**info, "version": "5.0.2"}), encoding="utf-8")


def test_a_damaged_cache_is_compiled_again(checkout):
    first, manifest, complete, label = checkout.built(), "manifest.json", "complete.sha256", "modules/label.js"
    for name, damage in {
        "no manifest": lambda cache: (cache / manifest).unlink(),
        "corrupt manifest": lambda cache: (cache / manifest).write_text('{"files":[', encoding="utf-8"),
        "older compiler": older_compiler,
        "missing complete marker": lambda cache: (cache / complete).unlink(),
        "missing module": lambda cache: (cache / label).unlink(),
        "half-written module": lambda cache: (cache / label).write_text("export const label = 'Ea", encoding="utf-8"),
    }.items():
        damage(checkout.cache)
        assert checkout.built() == first, name


def test_transpiler_or_tsconfig_changes_invalidate_cache_and_retranspile_all(checkout):
    first = checkout.built()
    manifest_path = checkout.cache / "manifest.json"
    initial_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert initial_manifest["scriptSha"] and initial_manifest["tsconfigSha"]

    def backdate_modules():
        for path in (checkout.cache / "modules").iterdir():
            os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        return checkout.written()

    stamped = backdate_modules()
    assert checkout.built() == first
    assert checkout.written() == stamped, "unchanged rebuild keeps cached modules"

    transpiler = checkout.root / "scripts/transpile_web.mjs"
    transpiler.write_text(transpiler.read_text(encoding="utf-8") + "\n// cache-invalidation test\n", encoding="utf-8")
    assert checkout.built() == first
    assert {name for name, when in checkout.written().items() if when != stamped[name]} == checkout.modules()
    after_script = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert after_script["scriptSha"] != initial_manifest["scriptSha"]

    stamped = backdate_modules()
    tsconfig = checkout.web / "tsconfig.json"
    tsconfig.write_text(tsconfig.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert checkout.built() == first
    assert {name for name, when in checkout.written().items() if when != stamped[name]} == checkout.modules()
    after_tsconfig = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert after_tsconfig["tsconfigSha"] != initial_manifest["tsconfigSha"]


def test_a_failed_build_publishes_nothing_and_leaves_no_trace_in_the_next(checkout):
    first = checkout.built()
    checkout.write("label.ts", "export const label: string = ;\n")
    failed = checkout.build()
    assert failed.returncode != 0 and "TS1109" in failed.stdout + failed.stderr
    assert not (checkout.dist / "index.html").exists()
    checkout.write("label.ts", SOURCES["label.ts"])
    assert checkout.built() == first

    # Full typechecking remains strict via `npm run typecheck` (including isolatedModules).
    checkout.write("label.ts", "export const label: string = 7;\n")
    tc = subprocess.run(shlex.split(json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["scripts"]["typecheck"]),
                        cwd=checkout.root, capture_output=True, text=True, timeout=120)
    assert tc.returncode != 0 and "TS2322" in tc.stdout + tc.stderr


def test_build_info_is_ignored_by_git_and_used_by_the_build_alone(checkout):
    def run(*command):
        return subprocess.run(command, cwd=checkout.root, check=True, capture_output=True, text=True,
                              timeout=120).stdout

    run("git", "init", "--quiet")
    run("git", "add", "--all")
    checkout.built()
    assert run("git", "ls-files", "--others", "--modified", "--exclude-standard") == ""
    assert (checkout.cache / "manifest.json").is_file() and (checkout.cache / "complete.sha256").is_file()

    kept = files(checkout.cache)
    run(*shlex.split(json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["scripts"]["typecheck"]))
    # A compile with tsconfig.json alone, as in the image, uses none of it.
    shutil.rmtree(checkout.dist)
    run("node", "node_modules/typescript/bin/tsc", "-p", "apps/web/tsconfig.json")
    assert set(files(checkout.dist / "assets")) == {"app.js", "label.js", "shape.js", "spare.js", "start.js"}
    assert files(checkout.cache) == kept
