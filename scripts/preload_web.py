#!/usr/bin/env python3
"""Add the same static module preload graph to local and container web artifacts (stdlib only)."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import re
import sys
import gzip
import json
import shutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.web_assets import PRECOMPRESSED, bundle_directory, bundle_version


# What opening the Schedule imports (page_code.ts plannerCode and scheduleLook).
SCHEDULE = ("planner_pages", "wb_schedule", "wb_dims")


def page_script(dist: Path) -> str:
    """The page's one module script: start.js, which opens the app (app.js) or draws the sign-in form."""
    return re.search(r'<script type="module" src="/assets/(?:[0-9a-f]{64}/)?([\w-]+\.js)"',
                     (dist / "index.html").read_text(encoding="utf-8")).group(1)


def module_names(dist: Path, *, later: bool = False, entry: str = "") -> list[str]:
    """The files the page's script (or `entry`) imports, directly or through another file; cycles and shared imports
    appear once. With `later`, also those behind an import(). Reads the bundler's output and the compiler's."""
    entry = entry or page_script(dist)
    assets = dist / 'assets'
    if not (assets / 'app.js').is_file():
        assets = bundle_directory(dist)
    imports = re.compile(r"""\b(?:from|import)\s*%s["']\./([\w-]+\.js)["']""" % (r"\(?\s*" if later else ""))
    seen, todo = set(), [entry]
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo += imports.findall((assets / name).read_text(encoding="utf-8"))
    return sorted(seen - {entry})


def add_preloads(dist: Path) -> None:
    """Run after copying public/index.html: retain its contents and add the required module links."""
    index = dist / "index.html"
    html = index.read_text(encoding="utf-8")
    # Only what the page's script needs to start, never a file behind an import(). Low: over one slow connection the app's
    # code, asked for at once, kept the logo waiting behind it for 13 s.
    names, script = module_names(dist), page_script(dist)
    links = "".join(f'<link rel="modulepreload" fetchpriority="low" href="/assets/{name}">' for name in names)
    app = module_names(dist, entry="app.js")
    # The Schedule's: startup.ts asks for them where the address opens it, and a coordinator's desktop while its first
    # page waits for its reads (lazy.ts preload).
    pages = [path.name for page in SCHEDULE for path in sorted((dist / "assets").glob(f"{page}-????????.js"))]
    files = {name for page in pages for name in [page, *module_names(dist, entry=page)]}.difference(names, app, ["app.js"])
    metas = f'<meta name="rota-schedule" content="{" ".join(sorted(files))}">' if files else ""
    if script != "app.js":
        # The app's own files, for a device that is signed in: startup.ts asks for them beside the page's script.
        rest = [name for name in ["app.js", *app] if name not in names]
        metas += f'<meta name="rota-app" content="{" ".join(rest)}">'
    html = html.replace('<script src="/assets/startup.js"', metas + '<script src="/assets/startup.js"', 1)
    index.write_text(html.replace('<script type="module"', links + "\n" + '<script type="module"', 1), encoding="utf-8")
    stamp_commit(dist)
    version_assets(dist)


def version_assets(dist: Path) -> None:
    """One content-addressed bundle; relative imports and CSS URLs keep working."""
    assets = dist / 'assets'
    version = bundle_version(assets)
    worker = assets / 'sw.js'
    worker_source = worker.read_text(encoding='utf-8') if worker.exists() else None
    # Stage inside the copied layer, then atomically publish the one versioned graph.
    staging = assets / f'.{version}.tmp'
    staging.mkdir()
    try:
        for source in assets.iterdir():
            if source == staging:
                continue
            target = staging / source.name
            try:
                os.replace(source, target)
            except OSError:
                if source.is_dir():
                    shutil.copytree(source, target)
                else:
                    shutil.copy2(source, target)
        bundle = assets / version
        os.replace(staging, bundle)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    for source in assets.iterdir():
        if source.name == version:
            continue
        if source.is_dir():
            shutil.rmtree(source)
        else:
            source.unlink()
    if worker_source is not None:
        (bundle / 'sw.js').unlink()
    files = sorted(path for path in bundle.rglob('*') if path.is_file() and path.suffix not in PRECOMPRESSED.values())

    def compress_one(source: Path) -> None:
        data = source.read_bytes()
        compressed = gzip.compress(data, mtime=0)
        if len(compressed) < len(data):
            source.with_name(source.name + '.gz').write_bytes(compressed)

    if len(files) > 8:
        with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
            list(pool.map(compress_one, files))
    else:
        for source in files:
            compress_one(source)
    index = dist / 'index.html'
    index.write_text(index.read_text(encoding='utf-8').replace('/assets/', f'/assets/{version}/'), encoding='utf-8')
    if worker_source is not None:
        # The files tests import modules by (bundle_web.mjs --module-files) are no part of the app, and the licence
        # texts are there to be read, not kept on every phone.
        code = {page_script(dist), 'startup.js', *module_names(dist, later=True)}
        shell = ['/'] + ['/' + path.relative_to(dist).as_posix() for path in files
                         if path.suffix != '.txt' and (path.suffix != '.js' or path.name in code)]
        (dist / 'sw.js').write_text(worker_source.replace('__BUNDLE_VERSION__', version)
            .replace('__SHELL_FILES__', json.dumps(shell)), encoding='utf-8')


def stamp_commit(dist: Path) -> None:
    """The page's own build commit (apps/web/src/build.ts), from the same ROTA_BUILD_COMMIT the server reports
    (apps/api/version.py build()): About Rota tells two builds of one version apart. Unset: left empty. It is in the
    page, not in the bundle, so a commit that changes no web file keeps every address and nobody downloads it again."""
    commit = os.getenv("ROTA_BUILD_COMMIT", "").strip()[:7]
    if not commit:
        return
    if not re.fullmatch(r"[0-9a-fA-F]+", commit):
        raise SystemExit("ROTA_BUILD_COMMIT must be a git commit id")
    index = dist / "index.html"
    html, tag = index.read_text(encoding="utf-8"), '<meta name="rota-web-commit" content="'
    if html.count(tag + '"') != 1:
        raise SystemExit("apps/web/public/index.html needs one empty rota-web-commit meta tag; see stamp_commit")
    index.write_text(html.replace(tag, tag + commit), encoding="utf-8")


if __name__ == "__main__":
    add_preloads(Path(sys.argv[1]))
