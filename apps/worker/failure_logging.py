"""Code metadata for worker failures."""
import os
from pathlib import Path
from traceback import walk_tb

from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from apps.api.db import is_transient_database_error
from apps.api.errors import Problem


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
    return {"exception_type": type(exc).__name__, "error_location": location, "error_frames": frames}
