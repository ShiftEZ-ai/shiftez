"""Shared CalVer + SemVer release version grammar, calendar validation, and ordering.

Pure standard library so both the API/contracts and minimal CI scripts share one source.
Both forms fit within ReleaseNote.version's String(20) column:
  - SemVer: (0|[1-9][0-9]{0,5}).(0|[1-9][0-9]{0,5}).(0|[1-9][0-9]{0,5})  (max 20 chars)
  - CalVer: YYYY.MM.DD.seq with seq in 0..9999999                         (max 18 chars)
CalVer always ranks above SemVer via fixed-width 5-tuples:
  - SemVer -> (0, major, minor, patch, 0)
  - CalVer -> (1, year, month, day, seq)
Sequence .0 is accepted on read/order paths and rejected on write/publish paths
(automated allocation starts at .1).
"""
from __future__ import annotations

from datetime import date
import re

SEMVER_PATTERN = r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})"
CALVER_PATTERN = (
    r"[0-9]{4}\.(0[1-9]|1[0-2])\.(0[1-9]|[12][0-9]|3[01])\.(0|[1-9][0-9]{0,6})"
)
RELEASE_VERSION_PATTERN = rf"^(?:{SEMVER_PATTERN}|{CALVER_PATTERN})$"
RELEASE_COMMIT_PATTERN = r"^[0-9a-fA-F]{40}$"

_SEMVER_RE = re.compile(rf"^{SEMVER_PATTERN}\Z")
_CALVER_RE = re.compile(
    r"^([0-9]{4})\.(0[1-9]|1[0-2])\.(0[1-9]|[12][0-9]|3[01])\.(0|[1-9][0-9]{0,6})\Z"
)
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}\Z")

VersionOrder = tuple[int, int, int, int, int]


def parse_release_version(
    version: str, *, allow_zero_sequence: bool = True
) -> VersionOrder:
    """Validate a SemVer or CalVer version and return its fixed-width order tuple."""
    if not isinstance(version, str) or len(version) > 20:
        raise ValueError(f"Invalid release version: {version!r}")
    match = _SEMVER_RE.match(version)
    if match is not None:
        return (0, int(match.group(1)), int(match.group(2)), int(match.group(3)), 0)
    match = _CALVER_RE.match(version)
    if match is not None:
        year = int(match.group(1))
        month = int(match.group(2))
        day = int(match.group(3))
        seq = int(match.group(4))
        try:
            date(year, month, day)
        except ValueError:
            raise ValueError(f"Invalid CalVer calendar date: {version!r}") from None
        if not allow_zero_sequence and seq == 0:
            raise ValueError(
                f"CalVer release sequence must be at least 1: {version!r}"
            )
        return (1, year, month, day, seq)
    raise ValueError(f"Invalid release version: {version!r}")


def release_version_order(version: str) -> VersionOrder:
    """Fixed-width ordering key for SemVer and CalVer (CalVer always > SemVer)."""
    return parse_release_version(version, allow_zero_sequence=True)


def is_valid_release_version(
    version: str, *, allow_zero_sequence: bool = True
) -> bool:
    try:
        parse_release_version(version, allow_zero_sequence=allow_zero_sequence)
        return True
    except ValueError:
        return False


def is_semver(version: str) -> bool:
    return (
        isinstance(version, str)
        and len(version) <= 20
        and _SEMVER_RE.match(version) is not None
    )


def is_calver(version: str, *, allow_zero_sequence: bool = True) -> bool:
    try:
        return parse_release_version(version, allow_zero_sequence=allow_zero_sequence)[
            0
        ] == 1
    except ValueError:
        return False


def is_valid_calver_tag(tag: str, *, allow_zero_sequence: bool = False) -> bool:
    return (
        isinstance(tag, str)
        and tag.startswith("v")
        and is_calver(tag[1:], allow_zero_sequence=allow_zero_sequence)
    )


def validate_release_version(version: str) -> str:
    """Validator for read/order/runtime paths (accepts SemVer and CalVer incl. .0)."""
    parse_release_version(version, allow_zero_sequence=True)
    return version


def validate_write_release_version(version: str) -> str:
    """Validator for write/publish paths (accepts SemVer and CalVer with seq >= 1)."""
    parse_release_version(version, allow_zero_sequence=False)
    return version


def validate_commit_sha(commit_sha: str) -> str:
    """Validate a 40-hex Git commit SHA and return its canonical lowercase form."""
    if not isinstance(commit_sha, str) or _COMMIT_SHA_RE.match(commit_sha) is None:
        raise ValueError("Commit SHA must be a 40-character hexadecimal string")
    return commit_sha.lower()
