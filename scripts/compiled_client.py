"""Share immutable client modules across CI workers, bound to the exact build inputs."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from packages.web_assets import COMPILED

STAMP = 'client-source.sha256'
CLIENT_MODULES_ENV = 'ROTA_CLIENT_MODULES'


def source_key(root=ROOT):
    names = subprocess.check_output(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--',
        'apps/web', 'package.json', 'package-lock.json', 'requirements/ci-runtimes.json',
        'scripts/build_web.py', 'scripts/bundle_web.mjs', 'scripts/preload_web.py', 'scripts/compiled_client.py', 'packages/web_assets.py'], cwd=root).decode().split('\0')
    digest = hashlib.sha256()
    for name in sorted(set(names) - {''}):
        digest.update(name.encode() + b'\0' + (root / name).read_bytes() + b'\0')
    return digest.hexdigest()


def stamped(key, root=ROOT):
    """True when apps/web/dist, and the compiled modules beside it, were built from exactly these sources."""
    stamp = root / 'apps/web/dist' / STAMP
    return stamp.is_file() and stamp.read_text() == key


def prepare(cache, root=ROOT):
    key = source_key(root)
    folder = cache / key
    # The job creates this before pytest starts; no worker ever writes here.
    if not (folder / STAMP).is_file() or (folder / STAMP).read_text() != key:
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache) as temporary:
            modules = Path(temporary) / 'modules'
            if stamped(key, root):
                shutil.copytree(root / COMPILED, modules)
            else:
                node = shutil.which('node')
                compiler = root / 'node_modules/typescript/bin/tsc'
                assert node and compiler.is_file(), 'Pinned TypeScript and Node are required for real client-logic tests'
                modules.mkdir()
                subprocess.run([node, str(compiler), '-p', str(root / 'apps/web/tsconfig.json'), '--outDir', str(modules)],
                               check=True, capture_output=True, text=True)
            # Out-of-tree clients need the same locked packages as the in-tree build, for both Node ESM and esbuild.
            (modules / 'node_modules').symlink_to(root / 'node_modules', target_is_directory=True)
            (modules / 'package.json').write_text('{"type":"module"}', encoding='utf-8')
            (modules / STAMP).write_text(key, encoding='utf-8')
            if folder.exists():
                shutil.rmtree(folder)
            modules.rename(folder)
    return folder


def shared_modules(root=ROOT):
    folder = Path(os.environ[CLIENT_MODULES_ENV])
    key = source_key(root)
    if folder.name != key or (folder / STAMP).read_text() != key:
        raise ValueError('Shared client modules differ from the current source/toolchain inputs')
    return folder


if __name__ == '__main__':
    if sys.argv[1:] == ['stamp']:
        (ROOT / 'apps/web/dist' / STAMP).write_text(source_key(), encoding='utf-8')
    elif not sys.argv[1:]:
        # A CI job tests the client it built or downloaded, so a wrong one is never quietly compiled again here.
        if not stamped(source_key()):
            raise SystemExit('apps/web/dist has no stamp of the current sources: it is missing or stale')
        folder = prepare(Path(os.environ['RUNNER_TEMP']) / 'rota-compiled-client')
        with open(os.environ['GITHUB_ENV'], 'a', encoding='utf-8') as output:
            output.write(f'{CLIENT_MODULES_ENV}={folder}\n')
    else:
        raise SystemExit('usage: compiled_client.py [stamp]')
