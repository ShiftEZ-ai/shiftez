"""Subscription polls keep calendar reads and usage off the global writer."""
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import calendar_feeds
from .calendar_feed_support import control_usage_clock


def test_calendar_render_is_read_only_and_usage_is_bounded(h, monkeypatch):
    feed = h.command('staff', 'calendar_feed.create', {})
    record_feed_use = calendar_feeds.record_feed_use
    writes = []

    def observe(conn, _cursor, _statement, _parameters, _context, _many):
        writes.append(bool(conn.info.get('rota_write')))

    event.listen(h.app.state.engine, 'before_cursor_execute', observe)
    monkeypatch.setattr('apps.api.main.enforce', lambda *args, **kwargs: None)
    monkeypatch.setattr(calendar_feeds, 'record_feed_use', lambda *args, **kwargs: None)
    try:
        with TestClient(h.app, base_url=h.settings.public_origin) as client:
            response = client.get(feed['path'])
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', observe)
    assert response.status_code == 200 and 'BEGIN:VCALENDAR' in response.text
    assert not any(writes), 'calendar rendering must not open a write transaction'

    seen = {}

    def refused(engine, operation, **kwargs):
        seen['remaining'] = kwargs['deadline'] - calendar_feeds.monotonic()
        raise RuntimeError('synthetic bounded usage failure')

    monkeypatch.setattr(calendar_feeds, 'monotonic', lambda: 10.0)
    monkeypatch.setattr(calendar_feeds, 'liveness_write', refused)
    record_feed_use(h.app.state.engine, feed['feed_id'], h.seed['organisation_id'])
    assert 0 < seen['remaining'] == calendar_feeds.USAGE_WRITE_SECONDS


def test_expired_calendar_usage_write_rolls_back_without_failing_the_feed(h, monkeypatch, caplog):
    feed = h.command('staff', 'calendar_feed.create', {})
    pending = []

    def expire_before_commit(db):
        pending.append(db.scalar(select(m.CalendarFeed.last_used_at).where(m.CalendarFeed.id == feed['feed_id'])))
        return calendar_feeds.USAGE_WRITE_SECONDS

    control_usage_clock(monkeypatch, elapsed_after_write=expire_before_commit)
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        response = client.get(feed['path'])
    assert response.status_code == 200 and 'BEGIN:VCALENDAR' in response.text
    assert len(pending) == 1 and pending[0] is not None
    assert [record.error_code for record in caplog.records
            if record.message == 'calendar_feed_usage_write_skipped'] == ['DatabaseWriteTimeout']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.CalendarFeed, feed['feed_id']).last_used_at is None


def test_calendar_response_survives_usage_write_failure(h, monkeypatch):
    feed = h.command('staff', 'calendar_feed.create', {})

    def refused(*args, **kwargs):
        raise RuntimeError('synthetic usage failure')

    monkeypatch.setattr(calendar_feeds, 'liveness_write', refused)
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        response = client.get(feed['path'])
    assert response.status_code == 200
    assert 'BEGIN:VCALENDAR' in response.text


def test_calendar_usage_binds_the_feed_organisation(h, monkeypatch):
    feed = h.command('staff', 'calendar_feed.create', {})
    observed = []
    original = calendar_feeds.liveness_write

    def capture(engine, operation, **kwargs):
        observed.append(engine.get_execution_options().get('rota_organisation_id'))
        return original(engine, operation, **kwargs)

    monkeypatch.setattr(calendar_feeds, 'liveness_write', capture)
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        assert client.get(feed['path']).status_code == 200
    assert observed == [h.seed['organisation_id']]


def test_calendar_usage_rejects_cross_organisation_and_paused_writes(h, monkeypatch):
    feed = h.command('staff', 'calendar_feed.create', {})
    engine = h.app.state.engine
    control_usage_clock(monkeypatch)

    with transaction(engine) as db:
        assert db.get(m.CalendarFeed, feed['feed_id']).last_used_at is None
    calendar_feeds.record_feed_use(
        engine, feed['feed_id'], '00000000-0000-4000-8000-000000000000'
    )
    with transaction(engine) as db:
        assert db.get(m.CalendarFeed, feed['feed_id']).last_used_at is None

    with transaction(engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).paused_at = (
            calendar_feeds.utc_now()
        )
    calendar_feeds.record_feed_use(engine, feed['feed_id'], h.seed['organisation_id'])
    with transaction(engine) as db:
        assert db.get(m.CalendarFeed, feed['feed_id']).last_used_at is None
