"""Open pages learn when someone else changes a rota, swap or request (pulse activity moves)."""
import pytest



def test_pulse_build_uses_the_complete_bundle_identity(h, tmp_path, monkeypatch):
    from apps.api import main
    from packages.web_assets import bundle_directory
    assert h.get('staff', '/api/pulse')['build'] == bundle_directory().name
    monkeypatch.setattr(main, 'WEB', tmp_path)
    for version in ('a' * 64, 'b' * 64):
        (tmp_path / 'index.html').write_text(f'<script type="module" src="/assets/{version}/app.js"></script>')
        assert h.get('staff', '/api/pulse')['build'] == version


def test_pulse_activity_moves_when_a_rota_changes(h):
    before = h.get('coordinator', '/api/pulse')['activity']
    w = h.workspace('Pulse rota')
    after_create = h.get('approver', '/api/pulse')['activity']
    h.shift(w)
    assert before < after_create < h.get('coordinator', '/api/pulse')['activity']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_the_look_of_an_open_page_finds_a_directly_run_check_nobody_announced(h, monkeypatch):
    """The announcement of a check is one message. Without it, the stream's own look has to notice the check, although
    no revision moved and no job ran it; and it asks the database for no more than before."""
    import asyncio
    import json
    from sqlalchemy import event
    from starlette.requests import Request
    from apps.api import live
    from apps.api.db import bind_organisation, transaction
    w = h.workspace('Checked rota')
    w = h.shift(w)['workspace']
    engine, department = h.app.state.engine, h.seed['department_id']
    monkeypatch.setattr(live, 'signal', lambda *_, **__: None)
    monkeypatch.setattr(live, 'changed', lambda *_, **__: None)

    async def at_once(*_):
        return None
    monkeypatch.setattr(live, 'wait', at_once)

    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def page():
        cookie = h.client('approver').cookies['rota_session']
        endpoint = next(route.endpoint for route in h.app.routes if route.path == '/api/events')
        response = await endpoint(Request({'type': 'http', 'method': 'GET', 'path': '/api/events',
                                           'headers': [(b'cookie', f'rota_session={cookie}'.encode())]}, receive))
        stream = response.body_iterator
        try:
            assert await anext(stream) == ': connected\n\n'
            first = json.loads((await anext(stream)).split('data: ', 1)[1])
            reply = await asyncio.to_thread(h.lifecycle, w, 'validate')
            chunk = await asyncio.wait_for(anext(stream), 15)
            assert chunk.startswith('event: pulse\n')
            return first, reply, json.loads(chunk.split('data: ', 1)[1])
        finally:
            await stream.aclose()

    first, reply, later = asyncio.run(page())
    assert reply['workspace']['revision'] == w['revision']
    # The page that asked for the check knows the value from its reply; every other one reads the rota again.
    assert first['activity'] < later['activity'] == reply['activity'] and not later['changes']
    statements = []
    note = lambda *args: statements.append(args[2])
    with transaction(engine) as db:
        bind_organisation(db, h.seed['organisation_id'])
        event.listen(engine, 'before_cursor_execute', note)
        try:
            assert live.activity(db, department) == later['activity']
        finally:
            event.remove(engine, 'before_cursor_execute', note)
    assert len(statements) == 1


def test_live_updates_stream_the_pulse_to_signed_in_people_only(h):
    import json
    from fastapi.testclient import TestClient
    with h.client('coordinator').stream('GET', '/api/events?once=true') as response:
        assert response.headers['content-type'].startswith('text/event-stream')
        lines = response.iter_lines()
        assert next(lines) == ': connected'
        assert next(lines) == ''
        assert next(lines) == 'event: pulse'
        assert json.loads(next(lines).removeprefix('data: '))['activity'] >= 0
    anonymous = TestClient(h.app, base_url=h.settings.public_origin)
    assert anonymous.get('/api/events').status_code == 401


@pytest.mark.postgres
def test_pulse_and_stream_survive_absent_or_malformed_web_index(pg, tmp_path, monkeypatch):
    import json
    from apps.api import main
    monkeypatch.setattr(main, 'WEB', tmp_path)
    for index in (None, '<html>No module yet</html>'):
        if index is not None:
            (tmp_path / 'index.html').write_text(index)
        assert pg.get('staff', '/api/pulse')['build'] is None
        with pg.client('coordinator').stream('GET', '/api/events?once=true') as response:
            assert response.status_code == 200
            lines = response.iter_lines()
            assert next(lines) == ': connected'
            assert next(lines) == ''
            assert next(lines) == 'event: pulse'
            assert json.loads(next(lines).removeprefix('data: '))['build'] is None
