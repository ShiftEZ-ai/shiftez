"""Application release number shared by the API, web client and Python package."""
import os
import re

from packages.contracts.release_version import (
    validate_commit_sha,
    validate_release_version,
)

__version__ = "0.1.10"


def deployed_release_id(*, fallback: str | None = None) -> str:
    """Runtime release id (CalVer/SemVer from SHIFTEZ_RELEASE_ID) or __version__."""
    raw = os.getenv("SHIFTEZ_RELEASE_ID", "").strip()
    if raw:
        return validate_release_version(raw)
    return __version__ if fallback is None else fallback


def deployed_release_commit(*, full_commit: bool = False) -> str | None:
    """Runtime commit SHA from SHIFTEZ_RELEASE_COMMIT, else image ROTA_BUILD_COMMIT."""
    raw = os.getenv("SHIFTEZ_RELEASE_COMMIT", "").strip()
    if raw:
        sha = validate_commit_sha(raw)
        return sha if full_commit else sha[:7]
    revision = os.getenv("ROTA_BUILD_COMMIT", "").strip()
    if full_commit and re.fullmatch(r"[0-9a-fA-F]{40}", revision):
        return revision
    return revision[:7] or None


def build(*, full_commit=False):
    """What this process runs: one image holds the API, the worker and the web client.
    The image build sets the commit and date (infra/Dockerfile build args); the deploy
    names the image (ROTA_IMAGE_DIGEST) and optional runtime release identity
    (SHIFTEZ_RELEASE_ID, SHIFTEZ_RELEASE_COMMIT). Unset outside an image."""
    revision = os.getenv("ROTA_BUILD_COMMIT", "").strip()
    commit = revision[:7] or None
    if full_commit and re.fullmatch(r"[0-9a-fA-F]{40}", revision):
        commit = revision
    image = os.getenv("ROTA_IMAGE_DIGEST", "").strip().rsplit("@", 1)[-1]
    return {"version": __version__, "commit": commit, "build_date": os.getenv("ROTA_BUILD_DATE", "").strip() or None,
            "image_digest": image[:19] if image.startswith("sha256:") else None,
            "dev_build": (os.getenv("ROTA_DEV_BUILD", "").strip() or None) if os.getenv("ROTA_DEPLOYMENT") == "dev" else None,
            # SemVer build metadata: two builds of one version (dev commits) still differ.
            "release": __version__ + (f"+{commit}" if commit else ""),
            "deployed_release_id": deployed_release_id(),
            "deployed_release_commit": deployed_release_commit(full_commit=full_commit)}


def release_evidence():
    """Redacted release identity safe for response, audit, and validation evidence."""
    value = build()
    return {key: value[key] for key in ("release", "commit", "image_digest")}
