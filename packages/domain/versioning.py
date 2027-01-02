"""Order-independent hashed revision stamps for domain engine versions.

Each engine maintains a ``frozenset[str]`` of opaque revision tokens instead of
a mutable sequential integer. Parallel branches add their own distinct token to
the set and merge without reserving numbers, while any added token produces a
deterministic, distinct currency/cache stamp.
"""

from collections.abc import Iterable
import hashlib

STAMP_HEX_LENGTH = 12
_HEX_CHARS = frozenset("0123456789abcdef")


def revision_stamp(prefix: str, revisions: frozenset[str] | Iterable[str]) -> str:
    """Return a deterministic ``<prefix>-<12-hex>`` stamp for an unordered revision set."""
    if not isinstance(prefix, str) or not prefix.strip():
        raise ValueError("prefix must be a non-empty string")
    clean_prefix = prefix.strip()
    if isinstance(revisions, (str, bytes)):
        raise TypeError(f"{clean_prefix}: revisions must be a collection of token strings, not {type(revisions).__name__}")
    cleaned: set[str] = set()
    for token in revisions:
        if not isinstance(token, str):
            raise TypeError(f"{clean_prefix}: revision tokens must be strings, got {type(token).__name__}")
        stripped = token.strip()
        if not stripped:
            continue
        if "\n" in stripped or "\r" in stripped:
            raise ValueError(f"{clean_prefix}: revision tokens must be single-line strings")
        cleaned.add(stripped)
    tokens = sorted(cleaned)
    if not tokens:
        raise ValueError(f"{clean_prefix}: revisions must not be empty")
    digest = hashlib.sha256("\n".join(tokens).encode("utf-8")).hexdigest()[:STAMP_HEX_LENGTH]
    return f"{clean_prefix}-{digest}"


def is_revision_stamp(value: object, prefix: str) -> bool:
    """Whether ``value`` is a hashed revision stamp produced by ``revision_stamp(prefix, ...)``."""
    if not isinstance(value, str) or not isinstance(prefix, str) or not prefix.strip():
        return False
    marker = f"{prefix.strip()}-"
    if not value.startswith(marker):
        return False
    suffix = value.removeprefix(marker)
    return len(suffix) == STAMP_HEX_LENGTH and all(ch in _HEX_CHARS for ch in suffix)
