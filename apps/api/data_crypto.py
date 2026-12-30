"""Shared AES-GCM envelopes for persisted integration and mailbox secrets, and for values handed to a client to give back.

These use the data key itself, or a `key` derived from it for one purpose (auth.purpose_key)."""
import base64
import binascii
import re
import secrets
from collections.abc import Iterable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def data_key_from_secret(value: str) -> bytes | None:
    if not value:
        return None
    try:
        key = (bytes.fromhex(value) if re.fullmatch(r"[0-9a-fA-F]{64}", value)
               else base64.b64decode(value, altchars=b"-_", validate=True))
        if len(key) != 32:
            raise ValueError
    except (ValueError, binascii.Error):
        raise RuntimeError("FMUC_DATA_KEY must be a 32-byte key encoded as base64 or 64 hexadecimal characters") from None
    return key


def configured_data_key(settings) -> bytes | None:
    return data_key_from_secret(settings.fmuc_data_key)


_KID = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")


def configured_data_keys(settings) -> dict[str, bytes]:
    """Return the active and retained deployment keys, keyed by their envelope id.

    ``FMUC_DATA_KEYS`` is a comma-separated ``kid=encoded-key`` list.  The legacy
    ``FMUC_DATA_KEY`` remains the current key and is exposed under
    ``fmuc_data_key_kid`` (``default`` unless configured).  Invalid or duplicate
    entries fail closed before any ciphertext is read.
    """
    current = configured_data_key(settings)
    kid = getattr(settings, "fmuc_data_key_kid", "default") or "default"
    if not _KID.fullmatch(kid):
        raise RuntimeError("FMUC_DATA_KEY_KID must contain 1-32 letters, numbers, '_' or '-'")
    keys: dict[str, bytes] = {}
    if current is not None:
        keys[kid] = current
    raw = getattr(settings, "fmuc_data_keys", "") or ""
    for entry in raw.split(','):
        if not entry:
            continue
        name, separator, encoded = entry.partition('=')
        if not separator or not _KID.fullmatch(name) or name in keys:
            raise RuntimeError("FMUC_DATA_KEYS must contain unique kid=key entries")
        keys[name] = data_key_from_secret(encoded)  # type: ignore[assignment]
    return keys


def _cipher(settings, key=None):
    key = key or configured_data_key(settings)
    if key is None:
        raise RuntimeError("FMUC_DATA_KEY requires a 32-byte key before storing or using secrets")
    return AESGCM(key)


def encrypt(value: str, context: bytes, settings, key: bytes | None = None) -> bytes:
    nonce = secrets.token_bytes(12)
    return nonce + _cipher(settings, key).encrypt(nonce, value.encode(), context)


def decrypt(value: bytes, context: bytes, settings, key: bytes | None = None) -> str:
    try:
        return _cipher(settings, key).decrypt(value[:12], value[12:], context).decode()
    except (InvalidTag, ValueError, UnicodeError):
        raise RuntimeError("Stored secret cannot be decrypted; restore the data key or reconnect") from None


def encrypt_secret(value: str, context: str, settings, key: bytes | None = None) -> str:
    return base64.urlsafe_b64encode(encrypt(value, context.encode(), settings, key)).decode()


def decrypt_secret(value: str, context: str, settings, key: bytes | None = None) -> str:
    try:
        envelope = base64.b64decode(value, altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        raise RuntimeError("Stored secret cannot be decrypted; restore the data key or reconnect") from None
    return decrypt(envelope, context.encode(), settings, key)


def encrypt_versioned(value: str, context: str | bytes, settings, *, kid: str | None = None) -> str:
    """Encrypt using a visible envelope key id while retaining AES-GCM AAD binding."""
    keys = configured_data_keys(settings)
    chosen = kid or getattr(settings, "fmuc_data_key_kid", "default") or "default"
    if chosen not in keys:
        raise RuntimeError("The requested data key is not configured")
    raw = encrypt(value, context.encode() if isinstance(context, str) else context, settings, keys[chosen])
    return f"v1.{chosen}.{base64.urlsafe_b64encode(raw).decode().rstrip('=')}"


def decrypt_versioned(value: str, context: str | bytes, settings) -> str:
    """Read versioned envelopes and the pre-rotation nonce+ciphertext format."""
    context_bytes = context.encode() if isinstance(context, str) else context
    if value.startswith("v1."):
        _, kid, encoded = value.split('.', 2) if value.count('.') == 2 else ("", "", "")
        keys = configured_data_keys(settings)
        key = keys.get(kid)
        if key is None:
            raise RuntimeError("Stored secret uses a retired or unavailable data key")
        try:
            raw = base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4))
        except (ValueError, binascii.Error):
            raise RuntimeError("Stored secret cannot be decrypted; restore the data key or reconnect") from None
        return decrypt(raw, context_bytes, settings, key)
    # Existing rows are deliberately dual-read during rotation.
    return decrypt_secret(value, context_bytes.decode() if isinstance(context_bytes, bytes) else context_bytes, settings)


def reencrypt_versioned(value: str, context: str | bytes, settings, *, kid: str | None = None) -> str:
    """Read an old/current envelope and write it with the selected current key."""
    return encrypt_versioned(decrypt_versioned(value, context, settings), context, settings, kid=kid)


def reencrypt_bounded(values: Iterable[str], context: str | bytes, settings, *, limit: int = 100,
                     kid: str | None = None) -> tuple[list[str], int]:
    """Re-encrypt at most ``limit`` values, returning transformed values and a count."""
    if limit < 1:
        raise ValueError("limit must be positive")
    output = []
    for index, value in enumerate(values):
        if index >= limit:
            break
        output.append(reencrypt_versioned(value, context, settings, kid=kid))
    return output, len(output)


def assert_key_retirable(values: Iterable[str], kid: str) -> None:
    """Refuse retirement while any retained envelope still references ``kid``."""
    if any(value.startswith(f"v1.{kid}.") for value in values):
        raise RuntimeError(f"Cannot retire data key {kid}; ciphertext still references it")
