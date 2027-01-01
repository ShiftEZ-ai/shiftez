"""Public build-artifact identity shared by the packager and HTTP asset server."""
import hashlib
import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / 'apps/web/dist'
WEB_V2 = Path(__file__).resolve().parents[1] / 'apps/web-v2/dist'
# What tsc made of each source file, before bundling (scripts/build_web.py), relative to the checkout.
COMPILED = '.run/web-build/modules'
# Encodings with a file compressed at build time beside the original, the smallest first.
PRECOMPRESSED = {'br': '.br', 'gzip': '.gz'}


def bundle_directory(web=WEB):
    """The index owns the running bundle's identity; never fall back to an unversioned copy."""
    versions = re.findall(r'<script type="module" src="/assets/([0-9a-f]{64})/(?:start|app)\.js"',
                          (web / 'index.html').read_text(encoding='utf-8'))
    if len(versions) != 1:
        raise ValueError('Expected one versioned web module entry point')
    return web / 'assets' / versions[0]


def available_bundle_version(web=WEB):
    """API-only instances have no frontend identity to announce to open tabs."""
    try:
        return bundle_directory(web).name
    except (FileNotFoundError, ValueError):
        return None


def asset_url(name, web=WEB):
    """Public URL for a trusted bundle-relative filename (branding, print and release probes)."""
    return '/' + (bundle_directory(web) / name).relative_to(web).as_posix()


def is_bundle_id(value):
    """A bundle's identity is the hex digest naming its asset directory (bundle_version)."""
    return bool(re.fullmatch('[0-9a-f]{' + str(hashlib.sha256().digest_size * 2) + '}', value))


def versioned_asset(path):
    version, separator, _ = path.lstrip('/').partition('/')
    return bool(separator and is_bundle_id(version))


def bundle_version(assets):
    digest = hashlib.sha256()
    # The compressed copies hold the same bytes and depend on the compressor's version, so they do not count.
    for path in sorted(p for p in assets.rglob('*') if p.is_file() and p.suffix not in PRECOMPRESSED.values()):
        if path.is_symlink():
            raise ValueError('Public build assets must be regular files')
        digest.update(path.relative_to(assets).as_posix().encode() + b'\0' + path.read_bytes() + b'\0')
    return digest.hexdigest()


def v2_asset_manifest(web=WEB_V2):
    """Read the v2 build manifest when present, returning an empty mapping otherwise."""
    manifest = Path(web) / "asset-manifest.json"
    if not manifest.is_file():
        return {}
    import json
    value = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("v2 asset manifest must be a JSON object")
    return value


def has_v2_bundle(web=WEB_V2):
    """Whether a complete v2 shell is available to serve."""
    root = Path(web)
    return (root / "index.html").is_file() and (root / "asset-manifest.json").is_file()
