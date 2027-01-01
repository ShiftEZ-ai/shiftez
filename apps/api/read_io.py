"""Health and immutable web files never queue behind synchronous API handlers."""
import asyncio
from contextlib import asynccontextmanager
import errno
import os
import stat
import mimetypes

from anyio import CancelScope
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.middleware.gzip import GZipMiddleware, GZipResponder, IdentityResponder
from starlette.requests import Request
from starlette.responses import FileResponse, MalformedRangeHeader, RangeNotSatisfiable, Response
from starlette.routing import Match
from starlette.staticfiles import NotModifiedResponse, StaticFiles
from packages.web_assets import PRECOMPRESSED, versioned_asset


async def background_io(function, *args):
    # asyncio's I/O executor is separate from Starlette/AnyIO's request capacity limiter.
    with CancelScope(shield=True):
        return await asyncio.to_thread(function, *args)


class _File:
    def __init__(self, file):
        self.file = file

    async def read(self, size):
        return await background_io(self.file.read, size)

    async def seek(self, offset):
        return await background_io(self.file.seek, offset)


class IndependentFileResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        if self.stat_result is None:
            self.stat_result = await background_io(os.stat, self.path)
            if not stat.S_ISREG(self.stat_result.st_mode):
                raise RuntimeError(f'File at path {self.path} is not a file.')
            self.set_stat_headers(self.stat_result)
        return await super().__call__(scope, receive, send)

    @asynccontextmanager
    async def _open_file(self):
        # Keep Starlette's streaming, range, HEAD and disconnect handling unchanged.
        file = await background_io(open, self.path, 'rb')
        try:
            yield _File(file)
        finally:
            await background_io(file.close)


class IndependentStaticFiles(StaticFiles):
    """Asset-only mount; Starlette still owns path containment and conditional responses."""
    def __init__(self, *args, cache_seconds=0, precompressed=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.cache_seconds, self.precompressed = cache_seconds, precompressed

    async def check_config(self):
        result = await background_io(os.stat, self.directory)
        if not stat.S_ISDIR(result.st_mode):
            raise RuntimeError(f'StaticFiles path {self.directory!r} is not a directory.')

    async def get_response(self, path, scope):
        if scope['method'] not in ('GET', 'HEAD'):
            raise HTTPException(405, headers={'Allow': 'GET, HEAD'})
        try:
            full_path, result = await background_io(self.lookup_path, path)
        except PermissionError:
            raise HTTPException(401) from None
        except ValueError:
            raise HTTPException(404) from None
        except OSError as exc:
            if exc.errno == errno.ENAMETOOLONG:
                raise HTTPException(404) from None
            raise
        if result is None or not stat.S_ISREG(result.st_mode):
            raise HTTPException(404)
        headers = Headers(scope=scope)
        versioned = versioned_asset(path)
        compressed = None
        media_type = mimetypes.guess_type(full_path)[0]
        # Select a file once. Recompressing an identity fallback would invalidate
        # its strong validator and make GET disagree with HEAD.
        scope["rota.static_file"] = True
        variants = versioned and self.precompressed and 'range' not in headers
        for encoding in accepted_encodings(scope):
            if encoding == 'identity':
                break
            if not variants:
                continue
            zipped, zipped_stat = await background_io(self.lookup_path, path + PRECOMPRESSED[encoding])
            if zipped_stat is not None and stat.S_ISREG(zipped_stat.st_mode):
                full_path, result, compressed = zipped, zipped_stat, encoding
                break
        else:
            response = IndependentFileResponse(full_path, stat_result=result, media_type=media_type)
            # Let Starlette return the original 400/416 for an invalid range.
            if 'range' in headers and ('if-range' not in headers or response._should_use_range(headers['if-range'])):
                try:
                    response._parse_range_header(headers['range'], result.st_size)
                except (MalformedRangeHeader, RangeNotSatisfiable):
                    return response
            return not_acceptable()
        response = IndependentFileResponse(full_path, stat_result=result, media_type=media_type)
        if versioned:
            response.headers['Vary'] = 'Accept-Encoding'
            if self.cache_seconds:
                response.headers['Cache-Control'] = f'public, max-age={self.cache_seconds}, immutable'
        if compressed:
            response.headers['Content-Encoding'] = compressed
        if self.is_not_modified(response.headers, headers):
            return NotModifiedResponse(response.headers)
        return response


def not_acceptable():
    return Response(status_code=406, headers={"Cache-Control": "no-store", "Vary": "Accept-Encoding"})


def _defer_validator(scope):
    """For gzip-only reads the actual representation must qualify before a 304 is possible."""
    app = scope.get("app")
    endpoint = scope.get("endpoint")
    if endpoint is None:
        route = next((r for r in getattr(app, "routes", ()) if r.matches(scope)[0] == Match.FULL), None)
        endpoint = getattr(route, "endpoint", None)
    if endpoint not in getattr(getattr(app, "state", None), "negotiated_reads", ()):
        return None
    original = Request(scope.copy())
    scope["headers"] = [(key, value) for key, value in scope["headers"] if key != b"if-none-match"]
    return original


def _read_override(scope, message, encodings, deferred, conditional):
    if scope.get("method") not in ("GET", "HEAD") or message["status"] not in (200, 304):
        return None
    state = getattr(scope.get("app"), "state", None)
    endpoint = scope.get("endpoint")
    identity_only = endpoint in getattr(state, "identity_reads", ())
    if not identity_only and endpoint not in getattr(state, "negotiated_reads", ()):
        return None
    database = scope.get("state", {}).get("database")
    if database and (database.write_intent or database.idempotency_replayed):
        return None
    if message["status"] == 304:
        if "identity" not in encodings and (identity_only or "gzip" not in encodings):
            return not_acceptable()
        return None
    headers = Headers(raw=message["headers"])
    if "content-length" not in headers:  # streaming response
        return None
    if headers.get("content-encoding", "identity").lower() not in encodings:
        return not_acceptable()
    # Tagged reads normally handle their own conditions before building the body.
    if not conditional or (deferred is None and "etag" in headers):
        return None
    from .services.conditional_reads import etag_matches, if_none_match

    if not etag_matches(if_none_match(deferred or Request(scope)), headers.get("etag")):
        return None
    response = NotModifiedResponse(headers)
    if "x-fmuc-stale" in headers:
        response.headers["X-FMUC-Stale"] = headers["x-fmuc-stale"]
    return response


class AcceptAwareGZipMiddleware(GZipMiddleware):
    """RFC-compliant Accept-Encoding negotiation (respects q=0 and case-insensitive tokens)."""

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        encodings = accepted_encodings(scope)
        if prefers_gzip(scope):
            async def serve(scope, receive, compress):
                async def send_file_or_compress(message):
                    await (send if scope.get("rota.static_file") else compress)(message)

                await self.app(scope, receive, send_file_or_compress)

            responder = GZipResponder(
                serve,
                self.minimum_size,
                compresslevel=self.compresslevel,
                thread_minimum_size=self.thread_minimum_size,
                exclude_content_types=self.exclude_content_types,
            )
        else:
            responder = IdentityResponder(
                self.app,
                self.minimum_size,
                exclude_content_types=self.exclude_content_types,
            )

        conditional = scope.get("method") in ("GET", "HEAD") and "if-none-match" in Headers(raw=scope["headers"])
        gzip_only = "identity" not in encodings and "gzip" in encodings
        deferred = _defer_validator(scope) if conditional and gzip_only else None
        replaced = False

        async def send_response(message):
            nonlocal replaced
            if replaced:
                return
            # Both Starlette responders append Accept-Encoding to a large response,
            # even if its route already varies on it for small bodies and 304s.
            if message["type"] == "http.response.start":
                for index, (name, value) in enumerate(message["headers"]):
                    if name == b"vary" and value.lower().count(b"accept-encoding") > 1:
                        fields = {}
                        for part in value.split(b","):
                            field = part.strip()
                            fields.setdefault(field.lower(), field)
                        message["headers"][index] = (name, b", ".join(fields.values()))
                if "identity" not in encodings or conditional:
                    override = _read_override(scope, message, encodings, deferred, conditional)
                    if override is not None:
                        replaced = True
                        await override(scope, receive, send)
                        return
            await send(message)

        try:
            await responder(scope, receive, send_response)
        finally:
            if deferred is not None:
                scope["headers"] = deferred.scope["headers"]


def prefers_gzip(scope):
    """The dynamic responder and the workspace byte cache both offer gzip and identity."""
    for encoding in accepted_encodings(scope):
        if encoding in ("gzip", "identity"):
            return encoding == "gzip"
    return False


def accepted_encodings(scope):
    """Rank once per request. Explicit identity competes on weight, implicit identity is a fallback."""
    if "rota.encodings" in scope:
        return scope["rota.encodings"]
    value = ",".join(Headers(scope=scope).getlist("accept-encoding"))
    qualities = {}
    for item in value.lower().split(','):
        encoding, *parameters = item.strip().split(';')
        encoding = encoding.strip()
        quality = 1.0
        for parameter in parameters:
            key, _, raw = parameter.strip().partition('=')
            if key == 'q':
                try:
                    quality = float(raw)
                except ValueError:
                    quality = 0
        qualities[encoding] = quality
    wanted = {encoding: qualities.get(encoding, qualities.get('*', 0)) for encoding in PRECOMPRESSED}
    if "identity" in qualities:
        wanted["identity"] = qualities["identity"]
    ordered = sorted((name for name, weight in wanted.items() if 0 < weight <= 1), key=wanted.get, reverse=True)
    if "identity" not in qualities and qualities.get("*") != 0:
        ordered.append("identity")
    scope["rota.encodings"] = tuple(ordered)
    return scope["rota.encodings"]
