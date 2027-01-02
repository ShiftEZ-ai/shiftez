"""A cover alert that an earlier version dropped is looked at once more: one notice for all duties still ahead."""
from collections import Counter
import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import event, insert, select, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from apps.api import models as m
from apps.api.db import make_engine, transaction
from apps.api.services import pwa_transport
from apps.worker import cover_alerts, email_delivery, main as worker, push_delivery, unsent
from packages.contracts import schemas as s
from packages.domain.time import aware
from .background_readers import guard_published_rotas, watched
from .test_cover_lead_alerts import enable_channels, record_absence, reopen
from .test_postgres_roles import runtime  # noqa: F401 (the worker's own connection)
from .test_published_operational import update_duty
from .test_pwa_push import ready  # noqa: F401
from .test_worker_published_rules import Clock, KIND, START, home, issued, neighbour

DAY = '2026-10-06T'
DUTIES = tuple((f'{DAY}{start}:00+02:00', f'{DAY}{end}:00+02:00') for start, end in (
    ('08:00', '10:00'), ('10:30', '12:00'), ('13:00', '15:00')))


BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


def dropped(h, clock, monkeypatch, *, hours=(24,), marked=False, duties=((START, f'{DAY}12:00:00+02:00'),),
            places=None):
    """A rota whose checks at these lead times were dropped, by an earlier version unless `marked`."""
    places = places or [home(h)]
    published = [issued(h, clock, place, duties=duties) for place in places][0]
    with monkeypatch.context() as earlier:
        earlier.setattr(cover_alerts, 'prepare', lambda db, events: {})
        for lead in hours:
            clock.now = aware(duties[-1][0]) - timedelta(hours=lead)
            for _ in places:  # One organisation in each pass.
                worker.dispatch_pending(h.app.state.engine)
    with transaction(h.app.state.engine, write=True) as db:
        rows = list(db.scalars(select(m.Outbox).where(m.Outbox.kind == KIND)))
        assert len(rows) == len(duties) * len(hours) * len(places) and {row.state for row in rows} == {'superseded'}
        if not marked:
            for row in rows:
                row.payload = {key: value for key, value in row.payload.items() if key != cover_alerts.EVERY_RULE}
    look_again()  # The update starts a new worker.
    return published


def look_again():
    worker._dropped_alerts_looked.clear()


def notices(h):
    """Each cover notice by person: (title, message)."""
    with transaction(h.app.state.engine) as db:
        found = {}
        for person, title, message in db.execute(select(m.Notification.identity_id, m.Notification.title, m.Notification.message)
                .join(m.Outbox, m.Outbox.id == m.Notification.outbox_id).where(m.Outbox.kind == KIND)):
            found.setdefault(person, []).append((title, message))
    return found


def told_once(h, title='Plain duty needs cover'):
    found = notices(h)
    assert h.seed['identities']['coordinator'] in found
    assert [[row[0] for row in rows] for rows in found.values()] == [[title]] * len(found), found
    return found


def before(duty, **left):
    return aware(duty[0]) - timedelta(**left)


@BOTH
def test_several_dropped_checks_become_one_notice_push_and_email(ready, clock, monkeypatch):  # noqa: F811
    h, engine, posts, emails = ready, ready.app.state.engine, [], []
    enable_channels(h)
    publication, _ = dropped(h, clock, monkeypatch, duties=DUTIES)
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: (posts.append(args) or 201, None))
    monkeypatch.setattr(email_delivery, 'send', lambda db, delivery, message, config, settings: emails.append(message))
    clock.now = before(DUTIES[0], hours=10)
    for _ in range(3):
        worker.dispatch_pending(engine)
        push_delivery.dispatch_pending(engine, h.settings)
        email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])
    [(_, message)] = told_once(h, '3 duties need cover')[h.seed['identities']['coordinator']]
    assert message == ('3 published duties are below their mandatory minimum cover. The first starts '
                       'Tue 06 Oct 2026 at 08:00. Open Schedule to arrange cover.')
    assert (len(posts), len(emails)) == (1, 1)
    reopen(h, 'coordinator')
    [note] = h.get('coordinator', f'/api/notifications?kind={KIND}')['notifications']
    first = next(row['id'] for row in h.get('coordinator', f'/api/publications/{publication}')['snapshot']['shifts']
                 if aware(row['start']) == aware(DUTIES[0][0]))
    assert note['link'] == {'publication_id': publication, 'shift_id': first, 'duty_date': '2026-10-06'}


@pytest.mark.parametrize('begun,title', [(1, '2 duties need cover'), (2, 'Plain duty needs cover'), (3, None)])
def test_a_duty_that_has_begun_is_never_in_the_notice(h, clock, monkeypatch, begun, title):
    dropped(h, clock, monkeypatch, duties=DUTIES)
    clock.now = aware(DUTIES[begun - 1][0])  # The last of them starts at this very moment.
    with transaction(h.app.state.engine, write=True) as db:
        # Only the lead time that was dropped: the other one has checks of its own for the duties ahead.
        db.get(m.Department, h.seed['department_id']).cover_alert_lead_hours = [24]
    for _ in range(3):
        worker.dispatch_pending(h.app.state.engine)
    if title is None:
        assert not notices(h)
    else:
        told_once(h, title)


@pytest.mark.parametrize('hours_left,leads,later', [(10, (24,), 1), (1, (24, 2), 0)])
def test_only_the_latest_lead_time_is_caught_up(h, clock, monkeypatch, hours_left, leads, later):
    dropped(h, clock, monkeypatch, hours=leads)
    clock.now = aware(START) - timedelta(hours=hours_left)
    worker.dispatch_pending(h.app.state.engine)
    told_once(h)
    clock.now = max(clock.now, aware(START) - timedelta(hours=2))
    worker.dispatch_pending(h.app.state.engine)
    assert {len(rows) for rows in notices(h).values()} == {1 + later}  # The shorter lead time has its own alert as always.


def test_a_second_pass_and_a_second_update_send_nothing_more(h, clock, monkeypatch):
    dropped(h, clock, monkeypatch, duties=DUTIES)
    clock.now = before(DUTIES[0], hours=10)
    engine = h.app.state.engine
    assert worker.dispatch_pending(engine)
    look_again()
    assert not worker.dispatch_pending(engine)
    sent = told_once(h, '3 duties need cover')
    with transaction(engine) as db:
        states = Counter(db.scalars(select(m.Outbox.state).where(m.Outbox.kind == KIND)))
    assert states == {'superseded': 3, 'available_in_app': 1}
    for _ in range(2):  # Each update starts a new worker on the same database.
        clock.step()
        updated = make_engine(h.settings.database_url, settings=h.settings)
        try:
            assert not worker.dispatch_pending(updated)
        finally:
            updated.dispose()
    assert notices(h) == sent


def test_an_alert_that_was_sent_before_the_update_is_never_sent_again(h, clock, monkeypatch):
    issued(h, clock, home(h))
    clock.now = aware(START) - timedelta(hours=24)
    worker.dispatch_pending(h.app.state.engine)
    sent = told_once(h)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.Outbox).where(m.Outbox.kind == KIND))
        row.payload = {key: value for key, value in row.payload.items() if key != cover_alerts.EVERY_RULE}
    for _ in range(3):
        clock.step()
        look_again()
        worker.dispatch_pending(h.app.state.engine)
    assert notices(h) == sent


def test_a_check_this_version_dropped_stays_final(h, clock, monkeypatch):
    dropped(h, clock, monkeypatch, marked=True)
    for _ in range(3):
        clock.step()
        look_again()
        worker.dispatch_pending(h.app.state.engine)
    assert not notices(h)


@BOTH
def test_a_pass_between_two_looks_costs_nothing(h, clock):
    # The clock stands still: the first pass of each minute also looks for due cover alerts, which costs reads of its own.
    engine, sent, passes = h.app.state.engine, [], []

    def one_pass():
        sent.clear()
        assert not worker.dispatch_pending(engine)
        passes.append((len(sent), sum('superseded' in str(parameters) for parameters in sent)))
    record = lambda connection, cursor, statement, parameters, context, executemany: sent.append(parameters)
    one_pass()  # Today's announcements and events are settled once.
    passes.clear()
    look_again()
    event.listen(engine, 'before_cursor_execute', record)
    try:
        for _ in range(3):  # The start of a worker, then two idle passes.
            one_pass()
        worker._dropped_alerts_looked[engine] -= 599
        one_pass()
        worker._dropped_alerts_looked[engine] -= 1
        for _ in range(2):  # Ten minutes later, and the pass after it.
            one_pass()
    finally:
        event.remove(engine, 'before_cursor_execute', record)
    assert [looked for _, looked in passes] == [1, 0, 0, 0, 1, 0]
    assert len({total for total, looked in passes if not looked}) == 1 and passes[0][0] == passes[1][0] + 1


def test_a_check_dropped_during_the_update_is_found_ten_minutes_later(h, clock, monkeypatch):
    """An earlier version may still run beside this one for a while."""
    dropped(h, clock, monkeypatch, duties=DUTIES)
    clock.now = before(DUTIES[0], hours=10)
    engine = h.app.state.engine
    worker._dropped_alerts_looked[engine] = time.monotonic()  # This worker looked just before the other one dropped them.
    worker.dispatch_pending(engine)
    assert not notices(h)
    worker._dropped_alerts_looked[engine] -= 600
    worker.dispatch_pending(engine)
    told_once(h, '3 duties need cover')


@pytest.fixture
def engine(h, request):
    """On PostgreSQL the worker's own connection."""
    owner = h.app.state.engine
    return request.getfixturevalue('runtime').worker_engine if owner.dialect.name == 'postgresql' else owner


def ordinary(h):
    """A notification that waits like any other; returns whether it has been delivered."""
    with transaction(h.app.state.engine, write=True) as db:
        row = m.Outbox(department_id=h.seed['department_id'], kind='availability', event_key=m.uid(), payload={
            'person_id': h.seed['people'][0], 'actor_id': h.seed['identities']['admin']}, next_attempt_at=m.now())
        db.add(row)
        db.flush()
        ident = row.id

    def delivered():
        with transaction(h.app.state.engine) as db:
            return (db.get(m.Outbox, ident).state == 'available_in_app'
                    and db.scalar(select(m.Notification.id).where(m.Notification.outbox_id == ident).limit(1)) is not None)
    return delivered


@pytest.mark.parametrize("extra", [{}, {"action": "submitted"}], ids=["step", "swap"])
def test_legacy_review_row_with_workspace_id_but_no_step_key_uses_main_audience(h, extra):
    from .governance_support import identity
    lead = identity(h, "lead", ["programme_lead"])
    disabled = identity(h, "disabled", ["approver"])
    seed = h.seed["identities"]
    workspace = h.workspace()
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, disabled).disabled = True
        row = m.Outbox(department_id=h.seed["department_id"], event_key=f"review:{workspace['id']}:legacy",
                       kind="review", payload={"workspace_id": workspace["id"], "actor_id": seed["admin"], **extra})
        db.add(row)
        db.flush()
        worker.deliver_notifications(db, row)
        recipients = set(db.scalars(select(m.Notification.identity_id).where(m.Notification.outbox_id == row.id)))
    assert recipients == {seed["coordinator"], seed["approver"], lead}


def looks(engine, monkeypatch):
    """The number of looks so far, from here on."""
    count, look = [], cover_alerts.organisations_with_dropped
    monkeypatch.setattr(cover_alerts, 'organisations_with_dropped', lambda db, now: count.append(1) or look(db, now))
    return lambda: len(count)


def marked(h):
    with transaction(h.app.state.engine) as db:
        return sum(cover_alerts.EVERY_RULE in payload for payload in db.scalars(
            select(m.Outbox.payload).where(m.Outbox.kind == KIND, m.Outbox.state == 'superseded')))


@BOTH
def test_ordinary_notifications_go_out_whatever_the_catch_up_does(h, engine, clock, monkeypatch):
    dropped(h, clock, monkeypatch, duties=DUTIES)
    clock.now = before(DUTIES[0], hours=10)
    first, count = ordinary(h), looks(engine, monkeypatch)

    def broken(db, organisation_id, now):
        assert first(), 'The catch-up ran before the ordinary notifications'
        raise RuntimeError('Synthetic fault')
    monkeypatch.setattr(cover_alerts, 'catch_up', broken)
    worker.dispatch_pending(engine)
    second = ordinary(h)
    worker.dispatch_pending(engine)
    assert first() and second() and count() == 1  # The next look is ten minutes away.


@BOTH
def test_a_check_that_cannot_be_read_is_set_aside_alone(h, engine, clock, monkeypatch, caplog):
    dropped(h, clock, monkeypatch, duties=DUTIES, places=[home(h), neighbour(h)])
    clock.now = before(DUTIES[0], hours=10)
    good = {'publication_id': m.uid(), 'shift_id': m.uid(), 'lead_hours': 24, 'note': 'Synthetic private words'}
    payloads = [{}, [], {**good, 'lead_hours': None}, {**good, 'lead_hours': '24'}, {**good, 'shift_id': None},
                {**good, 'publication_id': {'id': 1}}, {key: value for key, value in good.items() if key != 'lead_hours'}]
    # The first and the last id, so the readable checks of the department lie between them.
    rows = [{'id': f'{"0" if n % 2 else "z"}-unreadable-{n}', 'department_id': h.seed['department_id'], 'kind': KIND,
             'state': 'superseded', 'event_key': f'unreadable-{n}', 'next_attempt_at': m.now(), 'payload': payload}
            for n, payload in enumerate(payloads)]
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Outbox), rows)
    delivered, count = ordinary(h), looks(engine, monkeypatch)
    for _ in range(3):
        worker.dispatch_pending(engine)
    assert delivered() and count() == 1
    assert h.seed['identities']['b_coordinator'] in told_once(h, '3 duties need cover')
    worker._dropped_alerts_looked[engine] -= 600
    worker.dispatch_pending(engine)
    assert count() == 2
    logged = [record for record in caplog.records if record.message.startswith('cover_alert')]
    assert sorted(record.outbox_id for record in logged) == sorted(row['id'] for row in rows)  # each one once
    assert 'Synthetic private words' not in str([vars(record) for record in logged])
    assert marked(h) == 2 * len(DUTIES) + len(rows)


@BOTH
@pytest.mark.parametrize('code', [None, '53100'], ids=['lost', 'full disk'])
def test_a_short_database_trouble_marks_nothing(h, engine, clock, monkeypatch, code):
    """It is asked again a minute later, not after ten."""
    dropped(h, clock, monkeypatch, duties=DUTIES)
    clock.now = before(DUTIES[0], hours=10)
    delivered, count, duties = ordinary(h), looks(engine, monkeypatch), cover_alerts.cover.current_duties
    with monkeypatch.context() as trouble:
        def lost(*args, **kwargs):
            fault = Exception('synthetic: disk full' if code else 'connection failed: database is locked')
            fault.sqlstate = code
            raise OperationalError('SELECT 1', {}, fault)
        trouble.setattr(cover_alerts.cover, 'current_duties', lost)
        worker.dispatch_pending(engine)
        worker.dispatch_pending(engine)
    assert delivered() and count() == 1 and marked(h) == 0 and not notices(h)
    assert cover_alerts.cover.current_duties is duties
    worker._dropped_alerts_looked[engine] -= 60
    worker.dispatch_pending(engine)
    told_once(h, '3 duties need cover')


def test_a_change_before_the_notice_is_sent_keeps_its_duty(h, clock, monkeypatch):
    """The duties of an amended rota have new ids; the notice follows them."""
    publication, _ = dropped(h, clock, monkeypatch, duties=DUTIES)
    clock.now = before(DUTIES[0], hours=10)
    engine = h.app.state.engine
    with monkeypatch.context() as busy:
        def failed(*args):
            raise RuntimeError('Synthetic fault')
        busy.setattr(cover_alerts.cover, 'short_duties', failed)
        worker.dispatch_pending(engine)
    assert not notices(h)
    reopen(h, 'coordinator', 'approver')
    with transaction(engine) as db:
        absence = db.execute(select(m.Availability.id, m.Availability.revision).where(m.Availability.kind == 'actual_absence')).one()
    h.command('coordinator', 'availability.retract', {'reason': 'Correct the recorded absence'}, *absence)
    draft = h.workspace(base=publication)
    last = h.detail(draft)['shifts'][-1]
    amended = h.publish(update_duty(h, draft, last, location_id=h.seed['locations'][1]))['publication_id']
    record_absence(h, DUTIES[0][0], DUTIES[-1][1])
    clock.step()
    worker.dispatch_pending(engine)
    told_once(h, '3 duties need cover')
    [note] = h.get('coordinator', f'/api/notifications?kind={KIND}')['notifications']
    assert note['link']['publication_id'] == amended


@pytest.mark.postgres
def test_two_workers_at_once_send_one_notice(pg, runtime, clock, monkeypatch):  # noqa: F811
    dropped(pg, clock, monkeypatch, duties=DUTIES)
    clock.now = before(DUTIES[0], hours=10)
    url = runtime.worker_engine.url.render_as_string(hide_password=False)
    engines, both = [make_engine(url), make_engine(url)], threading.Barrier(2, timeout=30)
    look, arrived = cover_alerts.organisations_with_dropped, threading.local()

    def together(db, now):
        found = look(db, now)
        if not getattr(arrived, 'once', False):
            arrived.once = bool(found)
            both.wait()  # Each has found the dropped checks by now, and neither has written yet.
        return found

    def passes(engine):
        for _ in range(3):
            worker._dropped_alerts_looked.pop(engine, None)
            worker.dispatch_pending(engine)
        return arrived.once
    monkeypatch.setattr(cover_alerts, 'organisations_with_dropped', together)
    try:
        with watched(engines[0]) as seen, ThreadPoolExecutor(2) as pool:
            assert list(pool.map(passes, engines)) == [True, True]
    finally:
        for engine in engines:
            engine.dispose()
    seen.check('dropped alerts')
    told_once(pg, '3 duties need cover')


@pytest.mark.postgres
def test_each_organisations_dropped_alerts_are_looked_up_in_its_own_name(pg, runtime, clock, monkeypatch):  # noqa: F811
    """With row security on for published rotas too, a look without the name would find no duty and mark every check."""
    dropped(pg, clock, monkeypatch, duties=DUTIES, places=[home(pg), neighbour(pg)])
    clock.now = before(DUTIES[0], hours=10)
    guard_published_rotas(pg.app.state.engine)
    with watched(runtime.worker_engine) as seen:
        worker.dispatch_pending(runtime.worker_engine)
    seen.check('dropped alerts')
    assert pg.seed['identities']['b_coordinator'] in told_once(pg, '3 duties need cover')


@BOTH
@pytest.mark.parametrize('channel', ['email', 'push'])
@pytest.mark.parametrize('asked', [False, True], ids=['before the provider is asked', 'after it accepted'])
def test_a_database_fault_loses_no_alert_and_sends_none_twice(ready, clock, monkeypatch, channel, asked):  # noqa: F811
    h, engine, sent = ready, ready.app.state.engine, []
    enable_channels(h)
    dropped(h, clock, monkeypatch)
    clock.now = before((START,), hours=10)
    worker.dispatch_pending(engine)
    told_once(h)

    def cut(db):
        if engine.dialect.name == 'postgresql':
            db.execute(text('SELECT pg_terminate_backend(pg_backend_pid())'))
        fault = Exception('server closed the connection')
        fault.sqlstate = '57P01'
        raise OperationalError('SELECT 1', {}, fault)

    def turn():
        try:
            if channel == 'push':
                push_delivery.dispatch_pending(engine, h.settings)
            else:
                worker.process_one(engine, settings=h.settings)
        except SQLAlchemyError:
            return True

    def stored():
        with transaction(engine) as db:
            return db.execute(select(m.Outbox.state, m.Outbox.attempts).where(m.Outbox.kind == channel)).one()

    monkeypatch.setattr(email_delivery, 'send', lambda *args: sent.append('email'))
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: (sent.append('push') or 201, None))
    with monkeypatch.context() as trouble:
        if not asked and channel == 'email':
            trouble.setattr(email_delivery, '_notification_message', lambda db, *args: cut(db))
        elif not asked:
            trouble.setattr(push_delivery, 'payload', lambda db, *args: cut(db))
        elif channel == 'email':
            trouble.setattr(email_delivery, 'send', lambda db, *args: sent.append('email') or cut(db))
        else:
            trouble.setattr(push_delivery, 'finish', lambda db, *args, **values: cut(db))
        turn()
        with trouble.context() as still_down:
            still_down.setattr(unsent, 'retry_write', lambda *args: cut(SimpleNamespace(execute=lambda *_: None)))
            turn()
    for _ in range(3):
        turn()
        clock.now += timedelta(minutes=5)
    assert [name for name in sent if name == channel] == [channel]  # the main loop sends the push too
    assert stored() == (('failed', 1 if channel == 'push' or engine.dialect.name == 'sqlite' else 0) if asked else ('sent', 2))


def test_an_alert_is_not_put_back_after_a_later_try(ready, clock, monkeypatch):  # noqa: F811
    """The reply to the first time it was put back can be lost, and the alert sent meanwhile without a clear answer."""
    h, engine, department = ready, ready.app.state.engine, ready.seed['department_id']
    enable_channels(h)
    dropped(h, clock, monkeypatch)
    clock.now = before((START,), hours=10)
    worker.dispatch_pending(engine)

    def fails(*args, **values):
        raise RuntimeError('Synthetic fault')

    with monkeypatch.context() as trouble, pytest.raises(RuntimeError):
        trouble.setattr(email_delivery, 'dispatch', fails)
        email_delivery.dispatch_one(engine, h.settings, department)
    waiting = list(unsent._WAITING[engine.pool]['email'])
    unsent.put_back(engine, 'email')
    clock.now += timedelta(minutes=30)
    monkeypatch.setattr(email_delivery, 'send', fails)
    email_delivery.dispatch_one(engine, h.settings, department)
    unsent._WAITING[engine.pool]['email'] = waiting
    unsent.put_back(engine, 'email')
    with transaction(engine) as db:
        assert db.scalar(select(m.Outbox.state).where(m.Outbox.kind == 'email')) == 'failed'


@BOTH
@pytest.mark.parametrize('channel', ['email', 'push'])
def test_an_alert_that_cannot_be_put_back_at_first_is_sent_later_and_once(ready, clock, monkeypatch, channel):  # noqa: F811
    """Settings that cannot be read for a while stop the alert before its provider is asked, and then its way back."""
    h, engine, sent, now = ready, ready.app.state.engine, [], [time.monotonic()]
    enable_channels(h)
    dropped(h, clock, monkeypatch)
    clock.now = before((START,), hours=10)
    worker.dispatch_pending(engine)
    monkeypatch.setattr(email_delivery, 'send', lambda *args: sent.append('email'))
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: (sent.append('push') or 201, None))
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])  # it stands still, so a slow machine ends no wait early

    def later(seconds):
        now[0] += seconds
        clock.now += timedelta(seconds=seconds)

    def unreadable(*args, **values):
        raise ValueError('Synthetic settings that cannot be read')

    def turn():
        with contextlib.suppress(ValueError):
            if channel == 'push':
                push_delivery.dispatch_pending(engine, h.settings)
            else:
                unsent.put_back(engine, 'email')
                email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])

    def stored():
        with transaction(engine) as db:
            return db.scalar(select(m.Outbox.state).where(m.Outbox.kind == channel))

    with monkeypatch.context() as trouble:
        if channel == 'push':
            trouble.setattr(push_delivery, 'payload', lambda *args: (_ for _ in ()).throw(
                OperationalError('SELECT 1', {}, Exception('database is locked'))))
            with contextlib.suppress(OperationalError):
                turn()
            trouble.setattr(push_delivery.pwa, 'policy', unreadable)
        else:
            trouble.setattr(email_delivery.s.EmailSettings, 'model_validate', unreadable)
            turn()
        put_back = []
        unsent.remember(engine, channel, h.seed['organisation_id'], lambda db: put_back.append(1))
        turn()
        assert put_back == [1]  # the alert behind it is not held up
        later(61)
        turn()
    later(60)
    turn()
    assert sent == [] and stored() == 'failed'  # its second wait is two minutes long
    later(61)
    for _ in range(3):
        turn()
        later(3600)
    assert sent == [channel] and stored() == 'sent'
    assert not unsent._WAITING[engine.pool].get(channel)


def test_an_alert_that_can_never_be_put_back_is_given_up_and_named(h, monkeypatch, caplog):
    engine, tries, now = h.app.state.engine, [], [0.0]
    monkeypatch.setattr(unsent, 'retry_write', lambda engine, write: write(None))
    monkeypatch.setattr(unsent.time, 'monotonic', lambda: now[0])

    def fails(db):
        tries.append(now[0] / 60)
        raise RuntimeError('Synthetic fault')
    unsent.remember(engine, 'email', h.seed['organisation_id'], fails)
    for _ in range(24 * 60):
        unsent.put_back(engine, 'email')
        now[0] += 60
    assert tries == [0, 1, 3, 7, 15, 31, 63, 127, 255, 511]
    assert not unsent._WAITING[engine.pool].get('email')
    logged = [(row.levelname, row.will_retry) for row in caplog.records if row.message == 'unsent_alert_not_put_back']
    assert logged == [('WARNING', True)] * 9 + [('ERROR', False)]


@BOTH
def test_a_fence_that_was_never_stored_lifts_no_later_one(ready, clock, monkeypatch):  # noqa: F811
    h, engine, department, sent = ready, ready.app.state.engine, ready.seed['department_id'], []
    enable_channels(h)
    dropped(h, clock, monkeypatch)
    clock.now = before((START,), hours=10)
    worker.dispatch_pending(engine)
    monkeypatch.setattr(email_delivery, 'send', lambda *args: sent.append('email'))

    def gone(*args):
        fault = Exception('server closed the connection')
        fault.sqlstate = '57P01'
        raise OperationalError('COMMIT', {}, fault)

    def turn(commit_lost=None):
        """One try, in which the commit of that transaction is not applied."""
        begun = []

        @contextlib.contextmanager
        def failing(*args, **values):
            begun.append(1)
            with transaction(*args, **values) as db:
                yield db
                if len(begun) == commit_lost:
                    db.flush()
                    gone()

        with monkeypatch.context() as trouble, contextlib.suppress(OperationalError):
            trouble.setattr(email_delivery, 'transaction', failing)
            email_delivery.dispatch_one(engine, h.settings, department)

    turn(commit_lost=1)  # the fence itself
    with monkeypatch.context() as still_down:
        still_down.setattr(unsent, 'retry_write', gone)
        unsent.put_back(engine, 'email')
    turn(commit_lost=2)  # fenced again and sent, but the result is lost
    assert sent == ['email']
    for _ in range(3):
        clock.now += timedelta(minutes=5)
        unsent.put_back(engine, 'email')
        turn()
    assert sent == ['email']


def test_an_alert_that_always_fails_before_it_is_sent_comes_to_an_end(ready, clock, monkeypatch):  # noqa: F811
    h, engine, tries = ready, ready.app.state.engine, []
    enable_channels(h)
    dropped(h, clock, monkeypatch)
    clock.now = before((START,), hours=10)
    worker.dispatch_pending(engine)

    def fails(*args, **values):
        tries.append(1)
        raise RuntimeError('Synthetic fault')

    monkeypatch.setattr(email_delivery, 'dispatch', fails)
    for _ in range(12):
        with contextlib.suppress(RuntimeError):
            email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])
        unsent.put_back(engine, 'email')
        clock.now += timedelta(minutes=30)
    with transaction(engine) as db:
        child = db.scalar(select(m.Outbox).where(m.Outbox.kind == 'email'))
        limit = s.EmailSettings.model_validate(db.get(m.Department, child.department_id).email_settings).max_attempts
        assert (child.state, child.last_error, child.attempts, len(tries)) == ('failed', 'EMAIL_DELIVERY_ERROR', limit, limit)


@pytest.mark.parametrize('fault,expected', [(True, ('retry', 'EMAIL_DELIVERY_ERROR')), (False, ('failed', 'MAILBOX_UNAVAILABLE'))],
                         ids=['database', 'mailbox'])
def test_a_database_fault_while_opening_the_mailbox_says_nothing_about_it(ready, clock, monkeypatch, fault, expected):  # noqa: F811
    h, engine = ready, ready.app.state.engine
    enable_channels(h)
    dropped(h, clock, monkeypatch)
    clock.now = before((START,), hours=10)
    worker.dispatch_pending(engine)

    def access_token(*args):
        raise OperationalError('SELECT 1', {}, Exception('database is locked')) if fault else RuntimeError('Synthetic refusal')

    monkeypatch.setattr(email_delivery.mailboxes, 'access_token', access_token)
    monkeypatch.setattr(email_delivery, 'send', email_delivery.send_microsoft)
    email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])
    with transaction(engine) as db:
        assert db.execute(select(m.Outbox.state, m.Outbox.last_error).where(m.Outbox.kind == 'email')).one() == expected
