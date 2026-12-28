"""A published change that meets a held row while it prepares tries again within its budget; its save never does."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Event
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from apps.api import db as database, models as m
from apps.api.services import planning_preparation, published_changes
from .governance_support import identity
from .test_published_replace_hands_over import count, one_lead, roles

pytestmark = pytest.mark.postgres


@contextmanager
def limits(h, **values):
    engine = h.app.state.engine
    settings = engine.get_execution_options()['rota_write_settings']
    engine.update_execution_options(rota_write_settings=replace(settings, **values))
    try:
        yield
    finally:
        engine.update_execution_options(rota_write_settings=settings)


@contextmanager
def refusals(engine, then=lambda: None):
    """For each statement refused at PostgreSQL's lock limit, whether a write transaction ran it. ``then`` follows each,
    in the refused request: its transaction has failed, so it holds no lock."""
    found = []

    def failed(context):
        if getattr(context.original_exception, 'sqlstate', None) == '55P03':
            found.append('rota_write' in context.connection.info)
            then()
    event.listen(engine, 'handle_error', failed)
    try:
        yield found
    finally:
        event.remove(engine, 'handle_error', failed)


def hold_seats(connection, workspace):
    assert connection.execute(select(m.Assignment.id).join(m.Shift, m.Shift.id == m.Assignment.shift_id).where(
        m.Shift.workspace_id == workspace['id']).with_for_update(of=m.Assignment)).all()


def press(h, role, publication_id, duty, workspace, person, status, key=None):
    return h.command(role, 'publication.change', {
        'kind': 'replace', 'shift_id': duty['id'], 'person_id': person, 'assignment_id': duty['participants'][0]['id'],
        'reason': 'Arrange cover for a published duty', 'handover': {'team_lead_person_id': person, 'supervisors': []}},
        publication_id, workspace['revision'], status=status, key=key)


def test_a_press_that_waited_past_the_lock_limit_hears_that_the_rota_changed(pg, monkeypatch):
    h = pg
    _, able, other, *rota = one_lead(h)
    identity(h, 'second_coordinator', ['coordinator'])
    for role in ('coordinator', 'second_coordinator'):
        h.client(role)
    holding, refused, saved, restore = Event(), Event(), Event(), published_changes.restore_rows

    def hold_the_first(*args, **kwargs):
        result = restore(*args, **kwargs)
        if not holding.is_set():
            holding.set()  # the first press is preparing, with the seats' rows locked
            assert refused.wait(60), 'the second press met the held rows'
        return result
    monkeypatch.setattr(published_changes, 'restore_rows', hold_the_first)

    def wait_for_the_first():
        refused.set()
        assert saved.wait(60)
    with (limits(h, command_lock_timeout_ms=150), refusals(h.app.state.engine, wait_for_the_first) as found,
          ThreadPoolExecutor(2) as pool):
        first = pool.submit(press, h, 'coordinator', *rota, able, 200)
        assert holding.wait(60)
        second = pool.submit(press, h, 'second_coordinator', *rota, other, (200, 409, 503))
        try:
            won = first.result(120)
        finally:
            saved.set()
        lost = second.result(60)
    assert found == [False], 'one rolled-back pass was refused'
    assert lost['error']['code'] == 'STALE_REVISION', lost
    assert count(h, rota[0]) == 1 and roles(h, won['workspace']) == {able: (True, None)}


def test_a_row_that_stays_held_ends_the_press_with_its_budget(pg, monkeypatch):
    h = pg
    _, able, _, *rota = one_lead(h)
    before = roles(h, rota[2])
    real, start, refused_at = time.monotonic, time.monotonic(), []
    # The budget's clock stands still until the first refusal, so a slow host cannot spend the budget before it.
    clock = lambda: start + (real() - refused_at[0] if refused_at else 0)
    with (limits(h, command_lock_timeout_ms=100, command_write_budget_ms=600), monkeypatch.context() as patch,
          refusals(h.app.state.engine, lambda: refused_at or refused_at.append(real())) as found,
          h.app.state.engine.connect() as holder, holder.begin()):
        hold_seats(holder, rota[2])
        patch.setattr(database, 'time', SimpleNamespace(monotonic=clock, sleep=time.sleep))
        reply = press(h, 'coordinator', *rota, able, 503)  # answered while the rows are still held
        spent = real() - refused_at[0]
    assert reply['error']['code'] == 'COMMAND_WRITE_TIMEOUT'
    assert found and not any(found), 'only rolled-back passes ran'
    assert 0.55 < spent < 20, 'it kept trying until its budget ended, and no longer'
    assert count(h, rota[0]) == 0 and roles(h, rota[2]) == before


def test_a_save_refused_at_the_lock_limit_is_not_tried_again(pg, monkeypatch):
    h = pg
    _, able, _, *rota = one_lead(h)
    before, prepare, prepared = roles(h, rota[2]), planning_preparation.prepare_then_replay, []
    with limits(h, command_lock_timeout_ms=100), refusals(h.app.state.engine) as found:
        with h.app.state.engine.connect() as holder, holder.begin(), monkeypatch.context() as patch:
            def hold_before_the_save(*args, **kwargs):
                prepared.append(prepare(*args, **kwargs))
                hold_seats(holder, rota[2])
                return prepared[-1]
            patch.setattr(planning_preparation, 'prepare_then_replay', hold_before_the_save)
            reply = press(h, 'coordinator', *rota, able, 503, key='5574-the-same-press')
    assert reply['error']['code'] == 'COMMAND_WRITE_TIMEOUT'
    assert 'could not confirm whether this change was saved' in reply['error']['message']
    assert (found, len(prepared)) == ([True], 1), 'the save itself was refused, once'
    assert count(h, rota[0]) == 0 and roles(h, rota[2]) == before
    saved = press(h, 'coordinator', *rota, able, 200, key='5574-the-same-press')
    assert roles(h, saved['workspace']) == {able: (True, None)} and count(h, rota[0]) == 1
