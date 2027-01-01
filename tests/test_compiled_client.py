"""Compiled modules are immutable, source-bound, and prepared before xdist starts."""
import os
import shutil
import subprocess
import sys

import pytest

from scripts import compiled_client as client


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    files = {'.gitignore': '/apps/web/dist/\n/.run/\n', 'apps/web/src/a.ts': 'export const value = 1;',
             'apps/web/tsconfig.json': '{}', 'apps/web/public/index.html': '<main></main>',
             'package-lock.json': '{}', 'requirements/ci-runtimes.json': '{}', 'scripts/compiled_client.py': '# compiler'}
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=root, check=True)
    return root


@pytest.mark.parametrize('name', ['apps/web/src/a.ts', 'apps/web/src/new.ts', 'apps/web/tsconfig.json',
                                 'apps/web/public/index.html', 'package-lock.json',
                                 'requirements/ci-runtimes.json', 'scripts/compiled_client.py',
                                 'scripts/bundle_web.mjs'])
def test_key_changes_for_source_tree_toolchain_or_builder_but_not_build_output(checkout, name):
    before = client.source_key(checkout)
    bundle = checkout / 'apps/web/dist/assets'
    bundle.mkdir(parents=True)
    (bundle / 'a.js').write_text('stale build')
    assert client.source_key(checkout) == before
    (checkout / name).write_text('changed')
    assert client.source_key(checkout) != before


def test_exact_stamped_artifact_is_shared_and_worker_mutations_stay_private(checkout, tmp_path, monkeypatch):
    (checkout / 'node_modules').mkdir()
    bundle, modules = checkout / 'apps/web/dist', checkout / client.COMPILED
    bundle.mkdir(parents=True)
    modules.mkdir(parents=True)
    (modules / 'a.js').write_text('export const value = 1;')
    (bundle / client.STAMP).write_text(client.source_key(checkout))
    original_run = subprocess.run
    def no_compile(command, **kwargs):
        assert command[0] == 'git', 'Exact artifact must not recompile'
        return original_run(command, **kwargs)
    monkeypatch.setattr(client.subprocess, 'run', no_compile)
    cache = tmp_path / 'cache'
    first = client.prepare(cache, checkout)
    assert client.prepare(cache, checkout) == first
    monkeypatch.setenv('ROTA_CLIENT_MODULES', str(first))
    assert client.shared_modules(checkout) == first
    assert (first / 'node_modules').samefile(checkout / 'node_modules')
    worker = tmp_path / 'worker'
    shutil.copytree(first, worker)
    (worker / 'a.js').write_text('private mutation')
    assert (first / 'a.js').read_text() == 'export const value = 1;'
    assert (first / 'package.json').read_text() == '{"type":"module"}'
    (checkout / 'apps/web/src/a.ts').write_text('changed')
    with pytest.raises(ValueError, match='differ'):
        client.shared_modules(checkout)


@pytest.mark.parametrize('stamp', [None, 'wrong-key'])
def test_cold_or_stale_bundle_compiles_once_and_failed_compile_is_never_published(checkout, tmp_path, monkeypatch, stamp):
    compiler = checkout / 'node_modules/typescript/bin/tsc'
    compiler.parent.mkdir(parents=True)
    compiler.touch()
    if stamp:
        bundle = checkout / 'apps/web/dist'
        bundle.mkdir()
        (bundle / client.STAMP).write_text(stamp)
    calls = []
    original_run = subprocess.run
    def compile(command, **kwargs):
        if command[0] == 'git':
            return original_run(command, **kwargs)
        calls.append(command)
        assert kwargs['check'] and str(checkout / 'apps/web/tsconfig.json') in command
        (client.Path(command[-1]) / 'a.js').write_text('compiled')
    monkeypatch.setattr(client.shutil, 'which', lambda name: 'node')
    monkeypatch.setattr(client.subprocess, 'run', compile)
    cache = tmp_path / 'cache'
    folder = client.prepare(cache, checkout)
    assert (folder / 'a.js').read_text() == 'compiled'
    assert client.prepare(cache, checkout) == folder and len(calls) == 1
    (checkout / 'apps/web/src/a.ts').write_text('changed')
    def fail(command, **kwargs):
        if command[0] == 'git':
            return original_run(command, **kwargs)
        raise subprocess.CalledProcessError(1, 'tsc')
    monkeypatch.setattr(client.subprocess, 'run', fail)
    with pytest.raises(subprocess.CalledProcessError):
        client.prepare(cache, checkout)
    assert not (cache / client.source_key(checkout)).exists()


@pytest.fixture
def ci_check(checkout, tmp_path):
    """Runs the shards' real command in a checkout that has the web-build job's artifact, a compiler and the Node it needs."""
    for name in ('scripts/compiled_client.py', 'packages/web_assets.py'):
        (checkout / name).parent.mkdir(exist_ok=True)
        shutil.copy2(client.ROOT / name, checkout / name)
    compiler = checkout / 'node_modules/typescript/bin/tsc'
    compiler.parent.mkdir(parents=True)
    compiler.touch()
    for folder in ('apps/web/dist', client.COMPILED):
        (checkout / folder).mkdir(parents=True)
        (checkout / folder / 'a.js').write_text('export const value = 1;')
    env = {**os.environ, 'RUNNER_TEMP': str(tmp_path), 'GITHUB_ENV': str(tmp_path / 'env'), 'PYTHONDONTWRITEBYTECODE': '1'}

    def run(*arguments):
        return subprocess.run([sys.executable, 'scripts/compiled_client.py', *arguments], cwd=checkout, env=env,
                              capture_output=True, text=True)
    return run, tmp_path / 'env'


def test_a_shard_uses_the_downloaded_client_of_its_own_sources(checkout, ci_check, monkeypatch):
    run, output = ci_check
    assert run('stamp').returncode == 0
    result = run()
    assert result.returncode == 0, result.stderr
    name, folder = output.read_text().strip().split('=', 1)
    monkeypatch.setenv(name, folder)
    assert name == client.CLIENT_MODULES_ENV
    assert (client.shared_modules(checkout) / 'a.js').read_text() == 'export const value = 1;'


@pytest.mark.parametrize('damage', ['source', 'bundler', 'wrong stamp', 'no stamp', 'no bundle', 'no modules'])
def test_a_shard_refuses_a_stale_or_incomplete_client_instead_of_compiling_it(checkout, ci_check, damage):
    run, output = ci_check
    assert run('stamp').returncode == 0
    stamp = checkout / 'apps/web/dist' / client.STAMP
    if damage == 'source':
        (checkout / 'apps/web/src/a.ts').write_text('export const value = 2;')
    elif damage == 'bundler':
        (checkout / 'scripts/bundle_web.mjs').write_text('// changed')
    elif damage == 'wrong stamp':
        stamp.write_text('0' * 64)
    elif damage == 'no stamp':
        stamp.unlink()
    else:
        shutil.rmtree(checkout / ('apps/web/dist' if damage == 'no bundle' else client.COMPILED))
    result = run()
    assert result.returncode != 0
    assert ('FileNotFoundError' if damage == 'no modules' else 'missing or stale') in result.stderr
    assert not output.exists()  # No test can be pointed at these modules.
