"""Real web-artifact behavior; shipped build wiring is checked by the image qualification gate."""
import errno
from pathlib import Path
import re
import subprocess
import sys

import pytest
from apps.api.version import build
from scripts import preload_web
from scripts.preload_web import add_preloads, module_names, stamp_commit
from packages.web_assets import bundle_directory, bundle_version

pytestmark = [pytest.mark.integration, pytest.mark.invariant(guards=("apps/web/", "tests/test_browser"))]
ROOT = Path(__file__).resolve().parents[1]
PUBLIC = '<!doctype html><meta name="rota-web-commit" content=""><title>Fixture</title><script type="module" src="/assets/app.js"></script>'


def artifact(folder):
    assets = folder / 'assets'
    assets.mkdir(parents=True)
    (folder / 'index.html').write_text(PUBLIC, encoding='utf-8')
    modules = {'app.js': "import {a} from './alpha.js'; import {s} from './shared.js';",
               'alpha.js': "import {d} from './deep.js'; import {s} from './shared.js';",
               'deep.js': "import {a} from './alpha.js';", 'shared.js': '', 'unrelated.js': '',
               # As the bundler writes them: a file behind an import(), and one only tests import.
               'later-ABCD1234.js': 'import{s as a}from"./shared.js";', 'all-modules.js': ''}
    modules['app.js'] += 'void import("./later-ABCD1234.js");'
    modules['sw.js'] = (ROOT / 'apps/web/public/assets/sw.js').read_text()
    for name, source in modules.items():
        (assets / name).write_text(source, encoding='utf-8')
    return folder


def test_recursive_preloads_and_cli_produce_the_same_artifact(tmp_path, monkeypatch):
    monkeypatch.setenv('ROTA_BUILD_COMMIT', '0123456789abcdef')
    local = artifact(tmp_path / 'local')
    add_preloads(local)
    html = (local / 'index.html').read_text(encoding='utf-8')
    assert re.findall(r'href="(/assets/[^"]+)"', html) == [
        f'/assets/{version(local)}/alpha.js', f'/assets/{version(local)}/deep.js', f'/assets/{version(local)}/shared.js']
    assert html.endswith(f'<script type="module" src="/assets/{version(local)}/app.js"></script>')
    assert '<title>Fixture</title>' in html
    assert '<meta name="rota-web-commit" content="0123456">' in html

    packaged = artifact(tmp_path / 'cli')
    subprocess.run([sys.executable, str(ROOT / 'scripts/preload_web.py'), str(packaged)], check=True)
    assert (packaged / 'index.html').read_bytes() == (local / 'index.html').read_bytes()
    shell = (local / 'sw.js').read_text(encoding='utf-8')
    assert (packaged / 'sw.js').read_text(encoding='utf-8') == shell
    # The worker also keeps what an import() loads later, never the files only tests ask for.
    assert '/later-ABCD1234.js"' in shell and 'unrelated.js' not in shell and 'all-modules.js' not in shell


def test_missing_recursive_dependency_fails_without_rewriting_index(tmp_path):
    dist = artifact(tmp_path / 'broken')
    (dist / 'assets/deep.js').unlink()
    with pytest.raises(FileNotFoundError):
        add_preloads(dist)
    assert (dist / 'index.html').read_text(encoding='utf-8') == PUBLIC


def test_current_local_artifact_preloads_the_complete_reachable_graph():
    dist = ROOT / 'apps/web/dist'
    html = (dist / 'index.html').read_text(encoding='utf-8')
    actual = re.findall(r'<link rel="modulepreload" fetchpriority="low" href="/assets/([^"]+)">', html)
    assert actual and [Path(name).name for name in actual] == module_names(dist)


def test_the_start_up_recovery_is_requested_before_the_module_graph():
    """Issue 3273: the browser asks for the page's files in document order. Asked for after the app's module preloads
    and the app module, the start-up script failed with them in one burst of failed requests, and the start-up screen
    stayed with no app, no error and no Retry. It comes before the whole module graph."""
    html = (ROOT / 'apps/web/dist/index.html').read_text(encoding='utf-8')
    startup = [m.start() for m in re.finditer(r'<script src="/assets/[0-9a-f]{64}/startup\.js">', html)]
    graph = [m.start() for m in re.finditer(r'<link rel="modulepreload"|<script type="module"', html)]
    assert len(startup) == 1 and graph and startup[0] < min(graph), (startup, graph[:1])

def version(dist):
    return re.search(r'/assets/([0-9a-f]{64})/', (dist / 'index.html').read_text()).group(1)


def test_transitive_change_versions_the_entire_graph_and_precompression_is_exact(tmp_path):
    import gzip
    a, b = artifact(tmp_path / 'before'), artifact(tmp_path / 'after')
    (a / 'assets' / 'shared.js').write_text('export const value = "' + 'x' * 4096 + '";')
    (b / 'assets' / 'shared.js').write_text('export const value = "' + 'y' * 4096 + '";')
    add_preloads(a)
    add_preloads(b)
    assert version(a) != version(b)
    for dist in (a, b):
        path = dist / 'assets' / version(dist)
        assert (path / 'app.js').read_text().startswith("import {a} from './alpha.js'; import {s} from './shared.js';")
        assert list((dist / 'assets').iterdir()) == [path]
        assert gzip.decompress((path / 'shared.js.gz').read_bytes()) == (path / 'shared.js').read_bytes()
        assert (path / 'alpha.js').is_file() and (path / 'deep.js').is_file()
        assert f"rota-shell-{version(dist)}" in (dist / 'sw.js').read_text()
        assert f"/assets/{version(dist)}/app.js" in (dist / 'sw.js').read_text()


def test_exdev_versioning_matches_the_normal_tree(tmp_path, monkeypatch):
    normal = artifact(tmp_path / 'normal')
    exdev = artifact(tmp_path / 'exdev')
    for dist in (normal, exdev):
        (dist / 'assets' / 'shared.js').write_text('export const value = "' + 'x' * 4096 + '";')

    add_preloads(normal)
    expected = bundle_version(exdev / 'assets')
    real_rename = Path.rename

    def fail_lower_layer_rename(source, target):
        if source == exdev / 'assets' and target == exdev / expected:
            raise OSError(errno.EXDEV, 'cross-device link')
        return real_rename(source, target)

    monkeypatch.setattr(preload_web.Path, 'rename', fail_lower_layer_rename)
    add_preloads(exdev)

    def tree(root):
        return {path.relative_to(root).as_posix():
                (path.is_dir(), path.read_bytes() if path.is_file() else None)
                for path in root.rglob('*')}

    for dist in (normal, exdev):
        html = (dist / 'index.html').read_text(encoding='utf-8')
        bundle = dist / 'assets' / expected
        assert f'/assets/{expected}/app.js' in html
        assert list((dist / 'assets').iterdir()) == [bundle]
        assert not (dist / 'assets' / 'app.js').exists()
        assert list(bundle.rglob('*.gz'))
        worker = (dist / 'sw.js').read_text(encoding='utf-8')
        assert f'rota-shell-{expected}' in worker
        assert f'/assets/{expected}/app.js' in worker
    assert tree(normal) == tree(exdev)


def test_the_bundle_is_stamped_with_the_build_commit_the_server_reports(tmp_path, monkeypatch):
    # Control the compiled input: the real dist may already name a release.
    target = artifact(tmp_path) / 'index.html'
    before = bundle_version(tmp_path / 'assets')
    monkeypatch.delenv('ROTA_BUILD_COMMIT', raising=False)
    stamp_commit(tmp_path)
    assert target.read_text(encoding='utf-8') == PUBLIC  # unset: empty, as the server then reports none
    assert build()['commit'] is None
    monkeypatch.setenv('ROTA_BUILD_COMMIT', '0123456789abcdef')
    stamp_commit(tmp_path)
    assert 'content="0123456"' in target.read_text(encoding='utf-8')  # the same 7 characters as build()["commit"]
    assert build()['commit'] == '0123456'
    # A commit that changes no web file keeps the bundle's address: no open page downloads it again.
    assert bundle_version(tmp_path / 'assets') == before
    monkeypatch.setenv('ROTA_BUILD_COMMIT', "x';alert(1)//")
    with pytest.raises(SystemExit):
        stamp_commit(tmp_path)


def test_shipped_assets_have_one_copy_and_all_static_links_resolve():
    import json
    from packages.web_assets import asset_url
    web = ROOT / 'apps/web/dist'
    bundle = bundle_directory(web)
    assert list((web / 'assets').iterdir()) == [bundle]
    html = (web / 'index.html').read_text()
    for path in re.findall(r'(?:src|href)="(/assets/[^"]+)"', html):
        assert (web / path.lstrip('/')).is_file(), path
    assert not (bundle / 'manifest.webmanifest').exists(), 'the API owns the manifest (generated from branding)'
    assert asset_url('brand/emblem.png') in html
    assert (web / 'sw.js').is_file() and not (bundle / 'sw.js').exists()
    assert '__BUNDLE_VERSION__' not in (web / 'sw.js').read_text()
    assert '__SHELL_FILES__' not in (web / 'sw.js').read_text()


def test_the_shipped_bundle_is_a_few_minified_files_each_compressed_twice():
    """A start asks for a few files. Each has a smaller Brotli copy and a gzip copy of exactly its bytes."""
    import gzip
    import json
    dist = ROOT / 'apps/web/dist'
    bundle = bundle_directory(dist)
    start = ['start.js', 'startup.js', 'app.css', 'schedule_teams.css', *module_names(dist)]
    assert len(start) <= 20, start
    start += {'app.js', *module_names(dist, entry='app.js')} - set(start)
    start = [name for name in start if (bundle / name).stat().st_size > 200]  # a smaller one has nothing to gain
    for name in start:
        file = bundle / name
        zipped, smaller = (file.with_name(name + suffix).read_bytes() for suffix in ('.gz', '.br'))
        assert gzip.decompress(zipped) == file.read_bytes() and len(smaller) < len(zipped), name
        assert not re.search(rb'\n[ \t]*(//|/\*)', file.read_bytes()), name + ' keeps its comments'
    decoded = subprocess.run(['node', '-e', "const fs=require('fs'),z=require('zlib');process.stdout.write(JSON.stringify("
        "process.argv.slice(1).filter(f=>!z.brotliDecompressSync(fs.readFileSync(f+'.br')).equals(fs.readFileSync(f)))))",
        *(str(bundle / name) for name in start)], capture_output=True, text=True, check=True)
    assert json.loads(decoded.stdout) == []


def test_app_and_saved_schedule_keep_the_icon_attribution_inline():
    assert_inline_icon_attribution(ROOT / 'apps/web/dist')


def assert_inline_icon_attribution(dist):
    bundle = bundle_directory(dist)
    notice = (ROOT / 'apps/web/src/icons.ts').read_bytes().splitlines()[0]
    assert notice.startswith(b'/*!') and b'LICENSE-lucide.txt' in notice
    app = ['app.js', *module_names(dist, entry='app.js')]
    for names in (app, ['schedule_page.js']):
        scripts = [(bundle / name).read_bytes() for name in names]
        assert sum(script.count(notice) for script in scripts) == 1, names
        assert any(re.search(re.escape(notice) + rb'\S', script) for script in scripts), names


def test_browser_probes_never_import_an_unversioned_module():
    sources = [*(ROOT / 'tests').glob('test_browser*.py'), ROOT / 'tests/collection_fixture.py']
    assert not [p.name for p in sources if re.search(r"\bimport\(['\"]/assets/", p.read_text())]


def test_the_page_names_the_apps_files_and_the_schedules_apart_from_what_everyone_gets():
    """startup.ts asks for the app's files on a device that is signed in, and a coordinator's desktop for the Schedule's
    (lazy.ts preload): each list is the whole import graph less what was asked for already."""
    dist = ROOT / 'apps/web/dist'
    html = (dist / 'index.html').read_text(encoding='utf-8')
    everyone = {'start.js', *module_names(dist)}
    app, schedule = (set(re.search(f'<meta name="{name}" content="([^"]+)">', html).group(1).split())
                     for name in ('rota-app', 'rota-schedule'))
    assert app == {'app.js', *module_names(dist, entry='app.js')} - everyone
    opened = [path.name for name in ('planner_pages', 'wb_schedule', 'wb_dims')
              for path in bundle_directory(dist).glob(f'{name}-????????.js')]
    assert len(opened) == 3
    assert schedule == {file for name in opened for file in (name, *module_names(dist, entry=name))} - everyone - app


def test_cold_boot_js_chunk_count_stays_within_waterfall_ceiling(client_modules, tmp_path):
    """Cold page boots stay within a tight JS file ceiling (preventing 90+ chunk HTTP/1.1 waterfalls) in both
    the local --module-files build and the production image build while keeping non-Schedule pages deferred."""
    import shutil

    def check_dist(dist, label, check_brotli_cap=False):
        bundle = bundle_directory(dist)
        html = (dist / 'index.html').read_text(encoding='utf-8')
        signin = {'startup.js', 'start.js', *module_names(dist)}
        app_meta = set(re.search(r'<meta name="rota-app" content="([^"]+)">', html).group(1).split())
        sched_meta = set(re.search(r'<meta name="rota-schedule" content="([^"]+)">', html).group(1).split())
        home = signin | app_meta
        sched_week = home | sched_meta

        def closure(prefix):
            matches = list(bundle.glob(f'{prefix}-????????.js'))
            assert len(matches) == 1, f'{label}: expected 1 {prefix} chunk, got {matches}'
            entry = matches[0].name
            return {entry, *module_names(dist, entry=entry)}

        sched_month = sched_week | closure('schedule_layouts')
        settings_alone = home | closure('config_pages')
        settings_with_preload = sched_week | closure('config_pages')
        requests_alone = home | closure('requests')
        requests_with_preload = sched_week | closure('requests')

        assert len(signin) <= 4, f'{label}: sign-in JS files={sorted(signin)}'
        assert len(home) <= 6, f'{label}: home JS files={sorted(home)}'
        assert len(sched_week) <= 12, f'{label}: schedule week JS files={sorted(sched_week)}'
        assert len(sched_month) <= 12, f'{label}: schedule month JS files={sorted(sched_month)}'
        assert len(settings_alone) <= 9, f'{label}: settings JS files={sorted(settings_alone)}'
        assert len(settings_with_preload) <= 12, f'{label}: settings+preload JS files={sorted(settings_with_preload)}'
        assert len(requests_alone) <= 9, f'{label}: requests JS files={sorted(requests_alone)}'
        assert len(requests_with_preload) <= 12, f'{label}: requests+preload JS files={sorted(requests_with_preload)}'

        # Lazy deferral invariants: sign-in never pulls app.js; settings never statically imports Schedule entries.
        assert 'app.js' not in signin
        assert not any(n.startswith(('planner_pages-', 'wb_schedule-')) for n in settings_alone), sorted(settings_alone)

        if check_brotli_cap:
            br_bytes = sum(
                (bundle / f'{n}.br').stat().st_size if (bundle / f'{n}.br').is_file() else (bundle / n).stat().st_size
                for n in sched_week
            )
            assert br_bytes < 1350 * 1024, f'{label}: schedule Brotli bytes regressed ({br_bytes})'

    check_dist(ROOT / 'apps/web/dist', 'local(--module-files)')

    prod = tmp_path / 'prod'
    shutil.copytree(ROOT / 'apps/web/public', prod)
    subprocess.run(['node', 'scripts/bundle_web.mjs', str(client_modules), str(prod)], cwd=ROOT, check=True, timeout=120)
    add_preloads(prod)
    check_dist(prod, 'prod', check_brotli_cap=True)
    assert_inline_icon_attribution(prod)
