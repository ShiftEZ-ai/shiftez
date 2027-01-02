"""A server process leaves the loaded program out of its collections; an app inside another process changes nothing."""
import gc
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

from fastapi.testclient import TestClient

from apps.api.main import create_app
from apps.process_memory import MIDDLE_COLLECTIONS_BETWEEN_FULL

ROOT = Path(__file__).resolve().parents[1]
# The server that `python -m uvicorn apps.api.main:app` runs. It reports once it has started and then ends, so the test
# waits for no port and no clock.
SERVER = textwrap.dedent("""
    import gc, json
    import uvicorn

    states = {}

    def note(moment):
        states[moment] = {'threshold': gc.get_threshold(), 'frozen': gc.get_freeze_count()}

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            note('started')
            print('STATES ' + json.dumps(states), flush=True)
            self.should_exit = True

    note('before')
    config = uvicorn.Config('apps.api.main:app', host='127.0.0.1', port=0, log_level='warning', access_log=False)
    config.load()
    note('imported')
    Server(config).run()
""")


def test_a_server_process_freezes_the_loaded_program_and_collects_it_rarely(h):
    environment = {**os.environ, 'ROTA_ENV': 'test', 'DATABASE_URL': h.settings.database_url,
                   'PUBLIC_ORIGIN': 'http://127.0.0.1:8000', 'PYTHONPATH': str(ROOT)}
    server = subprocess.run([sys.executable, '-c', SERVER], cwd=ROOT, env=environment, capture_output=True, text=True)
    states = [json.loads(line.removeprefix('STATES ')) for line in server.stdout.splitlines() if line.startswith('STATES ')]
    assert len(states) == 1, server.stderr[-2000:]
    before, imported, started = (states[0][moment] for moment in ('before', 'imported', 'started'))

    # Importing the app changes nothing yet; the start does, before the first request.
    assert imported == before and before['frozen'] == 0
    young, middle, _ = before['threshold']
    assert started['threshold'] == [young, middle, MIDDLE_COLLECTIONS_BETWEEN_FULL]
    assert started['frozen'] > 100_000  # the program itself, not a handful of objects


def test_an_app_in_another_process_leaves_its_collections_alone(h):
    threshold, frozen = gc.get_threshold(), gc.get_freeze_count()
    app = create_app(h.settings)
    try:
        with TestClient(app, base_url=h.settings.public_origin) as client:
            assert client.get('/health/ready').json() == {'status': 'ready'}  # its start has run to the end
            # Not equal: the number falls when an object frozen earlier (tests/conftest.py) is released.
            assert gc.get_threshold() == threshold and gc.get_freeze_count() <= frozen
    finally:
        app.state.engine.dispose()
    assert gc.get_threshold() == threshold and gc.get_freeze_count() <= frozen


def test_a_test_worker_collects_like_an_api_process():
    assert gc.get_threshold()[2] == MIDDLE_COLLECTIONS_BETWEEN_FULL
    assert gc.get_freeze_count() > 0
