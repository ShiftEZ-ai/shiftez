"""Check Golden clinic body measurements against the middleware's undecoded output."""
import gzip
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import Response, StreamingResponse

from apps.api.read_io import AcceptAwareGZipMiddleware
from tests import test_golden_clinic_api as clinic


@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('encoding', ['identity', 'gzip'])
def test_first_and_warm_body_sizes(monkeypatch, streaming, encoding):
    payload = {'shifts': list(range(2048))}
    body = json.dumps(payload).encode()
    recompressed = len(gzip.compress(body, compresslevel=9, mtime=0))

    app = FastAPI()
    app.add_middleware(AcceptAwareGZipMiddleware, minimum_size=1024, compresslevel=4)

    @app.get('/')
    async def serve():
        if streaming:
            return StreamingResponse(iter([body[:1024], body[1024:]]))
        return Response(body)

    def measure(h, name, operation, **kwargs):
        # Only the SQL and clock instrumentation require a harness.
        return operation(), {'sql': {'SELECT': 1}, 'wall_seconds': 1, 'cpu_seconds': 1}

    monkeypatch.setattr(clinic, 'measure', measure)
    with TestClient(app, headers={'Accept-Encoding': encoding}) as client:
        with client.stream('GET', '/') as response:
            assert ('content-length' not in response.headers) == streaming
            assert response.headers.get('content-encoding', 'identity') == encoding
            sent = b''.join(response.iter_raw())
        assert (gzip.decompress(sent) if encoding == 'gzip' else sent) == body
        assert len(sent) != recompressed

        metrics = {}
        harness = SimpleNamespace(client=lambda role: client)
        assert clinic.read_twice(harness, metrics.__setitem__, 'GET', '/') == payload

    for phase in ('first', 'warm'):
        assert metrics[f'{phase}_bytes'] == len(body)
        assert metrics[f'{phase}_gzip_bytes'] == recompressed
        assert metrics[f'{phase}_encoded_body_bytes'] == len(sent)
        assert metrics[f'{phase}_gzip_responses'] == int(encoding == 'gzip')
        assert metrics[f'{phase}_identity_responses'] == int(encoding == 'identity')
