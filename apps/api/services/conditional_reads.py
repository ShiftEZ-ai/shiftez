"""Conditional JSON reads, after the caller has authorized and projected the current rows."""
import hashlib
import json

from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import Text, cast, func, select

from apps.api.schema import supported_revision


EMPTY_ROW_REVISION_STAMP = hashlib.sha256(b'').hexdigest()


def row_revision_stamp(db, query, *, dialect_name=None):
    """Digest an ordered stream of (ID, revision) pairs in the database."""
    dialect = dialect_name or db.get_bind().dialect.name
    if dialect == 'sqlite':
        # The ordered subquery also supports SQLite versions before ORDER BY in aggregates.
        rows = query.order_by(query.selected_columns.id).subquery()
        pairs = func.group_concat(func.json_array(rows.c.id, rows.c.revision), '')
        digest = func.sha256_hex(func.coalesce(pairs, ''))
    else:
        rows = query.subquery()
        item = cast(func.json_build_array(rows.c.id, rows.c.revision), Text)
        pairs = func.aggregate_strings(item, '').aggregate_order_by(rows.c.id)
        digest = func.encode(func.sha256(func.convert_to(func.coalesce(pairs, ''), 'UTF8')), 'hex')
    return select(digest).scalar_subquery()


def revision_etag(kind, *values):
    """Hash the schema head and bounded revision metadata for a representation validator."""
    return '"' + hashlib.sha256(json.dumps([kind, supported_revision(), *values], default=str, sort_keys=True,
                                             separators=(",", ":")).encode()).hexdigest()[:32] + '"'


def conditional_response(request, tag, *, cache_control="private, no-cache"):
    """Return a cheap 304 response when a revision-backed representation is unchanged.

    Callers compute ``tag`` from the small revision stamp for their resource before doing
    any large projection work.  The body hash helper below remains for projections whose
    stamp is not available until after their response has been built.
    """
    return _conditional(request, {"ETag": tag, "Cache-Control": cache_control})


def conditional_json_headers(request, tag, *, extra_vary=None):
    """One semantic validator for gzip and identity, even before the body size is known."""
    vary = f"Cookie, Accept-Encoding, {extra_vary}" if extra_vary else "Cookie, Accept-Encoding"
    return _conditional(request, {"ETag": "W/" + tag.removeprefix("W/"),
                                  "Cache-Control": "private, no-cache", "Vary": vary})


def _conditional(request, headers):
    opaque = headers["ETag"].removeprefix("W/")
    known = ",".join(request.headers.getlist("if-none-match"))
    if known.strip() == "*" or any(part.strip().removeprefix("W/") == opaque for part in known.split(",")):
        return Response(status_code=304 if request.method in {"GET", "HEAD"} else 412, headers=headers)
    return headers


def conditional_json(request, value, actor, *, tag=None, extra_vary=None):
    from apps.api.serialization import fast_json_response

    if isinstance(value, BaseModel):
        response = Response(content=value.model_dump_json().encode("utf-8"), media_type="application/json")
    else:
        response = fast_json_response(value)
    if tag is None:
        digest = hashlib.sha256(json.dumps([actor.identity_id, actor.department_id, actor.person_id,
                                           sorted(actor.roles)], separators=(",", ":")).encode())
        digest.update(response.body)
        tag = '"' + digest.hexdigest() + '"'
    headers = conditional_json_headers(request, tag, extra_vary=extra_vary)
    if isinstance(headers, Response):
        return headers
    response.headers.update(headers)
    return response
