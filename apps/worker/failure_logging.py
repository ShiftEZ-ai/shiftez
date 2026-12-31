"""Code metadata for worker failures."""
import os
from pathlib import Path
import re
from traceback import walk_tb

from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from apps.api.db import is_transient_database_error
from apps.api.errors import Problem

_SAFE_FINGERPRINT = re.compile(r'^[0-9a-fA-F]{16,128}$')


def database_was_away(exc):
    """No connection was free or the database could not be reached: it says nothing about the work itself."""
    return isinstance(exc, PoolTimeout) or is_transient_database_error(exc)


def failure_code(exc):
    """The code a stopped job stores: a refusal's own, DATABASE_UNAVAILABLE while the database cannot answer, else the
    exception's class name. Never SQLAlchemy's `code`: that is a link into its manual, and None on several classes."""
    if isinstance(exc, Problem):
        return exc.code
    if (database_was_away(exc)
            # A statement or lock that ran out of time.
            or isinstance(exc, DBAPIError) and getattr(exc.orig, 'sqlstate', None) in {'57014', '55P03'}):
        return 'DATABASE_UNAVAILABLE'
    return type(exc).__name__


def exception_chain(exc):
    """Ordered exception class names across __cause__/__context__, never message text."""
    chain, seen = [], set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(type(current).__name__)
        current = (current.__cause__ if current.__cause__ is not None or current.__suppress_context__
                   else current.__context__)
    return chain


def preparation_input_fields(claim):
    """Safe redacted input metadata for generation preparation failure logs."""
    snapshot = claim.get('input') if isinstance(claim, dict) and isinstance(claim.get('input'), dict) else {}
    manifest = snapshot.get('input_manifest') if isinstance(snapshot.get('input_manifest'), dict) else {}
    dirty_hint = manifest.get('dirty_hint') if isinstance(manifest.get('dirty_hint'), dict) else {}
    workspace = snapshot.get('workspace') if isinstance(snapshot.get('workspace'), dict) else {}
    input_revision = dirty_hint.get('input_revision')
    if not isinstance(input_revision, int) or isinstance(input_revision, bool):
        workspace_revision = workspace.get('revision')
        input_revision = (workspace_revision if isinstance(workspace_revision, int)
                          and not isinstance(workspace_revision, bool) else None)
    fingerprint = None
    for candidate in (claim.get('input_fingerprint') if isinstance(claim, dict) else None,
                      snapshot.get('fingerprint')):
        if isinstance(candidate, str) and _SAFE_FINGERPRINT.fullmatch(candidate):
            fingerprint = candidate
            break
    return {'input_revision': input_revision, 'input_fingerprint': fingerprint}


def job_exception_fields(exc):
    # Walk code metadata without reading source lines or formatting the exception.
    root = Path(os.path.abspath(__file__)).parents[2]
    frames = []
    location = None
    for frame, line in walk_tb(exc.__traceback__):
        function = frame.f_code.co_name
        location = {"module": frame.f_globals.get("__name__"), "function": function, "line": line}
        path = Path(os.path.abspath(frame.f_code.co_filename))
        if path.is_relative_to(root):
            file = path.relative_to(root).as_posix()
            if file.startswith(("apps/", "packages/")):
                frames.append({"file": file, "line": line, "function": function})
    first_app_frame = (f"{frames[-1]['file']}:{frames[-1]['line']}:{frames[-1]['function']}"
                       if frames else None)
    return {
        "exception_type": type(exc).__name__,
        "exception_chain": exception_chain(exc),
        "first_app_frame": first_app_frame,
        "error_location": location,
        "error_frames": frames,
    }
