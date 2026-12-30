"""Unauthenticated, redacted service status projection.

The public surface intentionally exposes a small allowlisted vocabulary. Host files may contain operator notes or
identifiers, so they are read only to derive a state and are never returned verbatim.
"""
from datetime import datetime, timezone
from pathlib import Path

def _health_state(directory: str) -> str:
    path = Path(directory) / "health.txt"
    try:
        if path.is_symlink():
            return "unknown"
        with open(path, "rb") as stream:
            raw = stream.read(1024).decode("utf-8", errors="ignore").strip().lower()
    except (FileNotFoundError, OSError):
        return "unknown"
    # Operators may append a private note after the state. Only the first token is considered, and the note is never
    # returned to the caller.
    state = raw.splitlines()[0].split(maxsplit=1)[0] if raw else ""
    if state in {"ok", "healthy", "ready", "operational", "up"}:
        return "operational"
    if state in {"outage", "down", "unavailable"}:
        return "outage"
    if state in {"degraded", "warning", "warn"}:
        return "degraded"
    return "unknown"


def projection(directory: str) -> dict:
    state = _health_state(directory)
    now = datetime.now(timezone.utc).isoformat()
    return {
        "status": state,
        "updated_at": now,
        "services": [{"name": "ShiftEZ application", "status": state}],
        "incidents": [],
        "maintenance": [],
    }


def html(directory: str, *, stylesheet_url: str = "/assets/status.css", script_url: str = "/assets/status.js") -> str:
    """Small shell for a separate public page. Data is loaded by the external same-origin asset."""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>Service status</title><link rel="stylesheet" '
            f'href="{stylesheet_url}"></head><body><main id="status"><h1>Service status</h1><p id="summary">'
            f'Checking current service health…</p><section id="services" aria-live="polite"></section><h2>Contact support</h2>'
            f'<p>Need help? Sign in to send a support request with safe technical context.</p><a class="button" href="/">'
            f'Open ShiftEZ</a></main><script src="{script_url}" defer></script></body></html>')
