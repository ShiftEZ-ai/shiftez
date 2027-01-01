"""Retrieve real published workbooks with the API, database and renderer unavailable."""

from datetime import UTC, date, datetime, timedelta
import json
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import continuity, continuity_workbook, schedule
from apps.worker import emergency_delivery as delivery
from .clock_support import freeze_clock
from .test_emergency_directory import provision
from . import test_organisation_isolation as isolation
from .unit_seed import fast_publish, fast_shift, fast_workspace

tenants = isolation.tenants
runtime = isolation.runtime


def enroll(h, path, **overrides):
    config = dict(organisation_id=h.seed['organisation_id'], department_id=h.seed['department_id'],
                  coordinator_id=h.seed['identities']['coordinator'])
    return provision(path, **{**config, **overrides})


def offline(h, path, monkeypatch, publication_id, names):
    def unavailable(*args, **kwargs):
        pytest.fail('retrieval relied on the unavailable service')

    with monkeypatch.context() as outage:
        outage.setattr(h.app.state.engine, 'connect', unavailable)
        outage.setattr(h, 'client', unavailable)
        outage.setattr(continuity, 'build_published_workbook', unavailable)
        file, = path.glob('rota_*.xlsx')
        with ZipFile(file) as archive:
            assert archive.testzip() is None
            assert all(b'Synthetic assignment for independent validation' not in archive.read(part)
                       for part in archive.namelist())
        book = continuity_workbook.prepare_workbook(file.read_bytes())
        assert book.publication_id == publication_id
        assert [row['cells'][6] for row in book.rows] == names
        return file


def test_offline_retrieval_after_first_publication_amendment_and_age(h, tmp_path, monkeypatch, caplog):
    engine = h.app.state.engine
    path = tmp_path / 'private'
    row = enroll(h, path)
    monkeypatch.setenv('ROTA_EMERGENCY_DIRECTORIES', json.dumps([row.model_dump()]))
    first = fast_publish(h, fast_shift(h, fast_workspace(h))['workspace'])['publication_id']
    with transaction(engine) as db:
        names = [db.get(m.Person, pid).display_name for pid in h.seed['people'][:2]]
    delivery.tick(engine, delivery.configured())
    original = offline(h, path, monkeypatch, first, names[:1])
    working = tmp_path / 'working.xlsx'
    working.write_bytes(original.read_bytes())
    delivery.tick(engine, delivery.configured())  # restart, same version
    assert original.read_bytes() == working.read_bytes()
    amendment = fast_workspace(h, base=first)
    changed = fast_shift(h, amendment, '2026-10-06T08:00:00+03:00', '2026-10-06T12:00:00+03:00',
                         people=[h.seed['people'][1]])
    second = fast_publish(h, changed['workspace'])['publication_id']
    with monkeypatch.context() as failure:
        def refuse(*args):
            raise ValueError('sensitive workbook details')

        failure.setattr(continuity, 'build_published_workbook', refuse)
        delivery.tick(engine, delivery.configured())
        assert not list(path.glob('*.xlsx'))  # known superseded, even if its successor failed
        assert caplog.records[-1].stage == 'workbook'
        assert 'sensitive workbook details' not in str(vars(caplog.records[-1]))
    delivery.tick(engine, delivery.configured())
    updated = offline(h, path, monkeypatch, second, names)
    assert not original.exists()
    freeze_clock(monkeypatch, m.now() + timedelta(minutes=row.refresh_minutes))
    delivery.tick(engine, delivery.configured())
    refreshed = offline(h, path, monkeypatch, second, names)
    assert refreshed != updated and not updated.exists()
    assert continuity_workbook.prepare_workbook(working.read_bytes()).publication_id == first
    with transaction(engine) as db:
        events = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'schedule.export')).all()
        assert sorted(event.target_id for event in events) == sorted([first, second, second])
        assert all(event.actor_id == row.coordinator_id and event.department_id == row.department_id for event in events)
    with transaction(engine, write=True) as db:
        db.get(m.Identity, row.coordinator_id).disabled = True
    delivery.tick(engine, delivery.configured())
    assert not refreshed.exists() and working.exists()


def test_enrollment_cannot_mix_organisations_departments_or_identities(tenants, tmp_path, caplog):
    h, _, other, sibling = tenants
    fast_publish(h, fast_shift(h, fast_workspace(h))['workspace'])
    for i, override in enumerate((
            {'organisation_id': other['organisation_id']}, {'department_id': sibling['id']},
            {'coordinator_id': other['identities']['b_coordinator']},
            {'coordinator_id': h.seed['identities']['staff']})):
        path = tmp_path / str(i)
        row = enroll(h, path, **override)
        delivery.Delivery(row).refresh(h.app.state.engine)
        assert caplog.records[-1].stage == 'authority'
        assert not list(path.glob('*.xlsx'))


@pytest.mark.parametrize('shortened', [False, True], ids=['natural', 'early-cut'])
def test_last_night_survives_local_midnight_until_duty_ends(h, tmp_path, monkeypatch, shortened):
    engine = h.app.state.engine
    path = tmp_path / 'private'
    row = enroll(h, path, days=1)
    w = fast_workspace(h, end='2026-10-11' if shortened else '2026-10-05')
    shift = fast_shift(h, w, '2026-10-04T20:00:00+02:00', '2026-10-05T08:00:00+02:00')
    first = fast_publish(h, shift['workspace'])['publication_id']
    with transaction(engine, write=True) as db:
        if shortened:
            db.get(m.Publication, first).effective_until = date(2026, 10, 5)
        name = db.get(m.Person, h.seed['people'][0]).display_name
    midnight = datetime(2026, 10, 4, 22, tzinfo=UTC)
    freeze_clock(monkeypatch, midnight - timedelta(minutes=1))
    worker = delivery.Delivery(row)
    worker.refresh(engine)
    original = offline(h, path, monkeypatch, first, [name])
    freeze_clock(monkeypatch, midnight)
    worker.refresh(engine)
    assert original.exists()
    freeze_clock(monkeypatch, midnight + timedelta(hours=7, minutes=59))
    worker.refresh(engine)
    refreshed = offline(h, path, monkeypatch, first, [name])
    assert refreshed != original
    freeze_clock(monkeypatch, midnight + timedelta(hours=8))
    worker.refresh(engine)
    assert not list(path.glob('*.xlsx'))


def test_carryover_and_today_share_one_day_window_until_archive(h, tmp_path, monkeypatch):
    engine = h.app.state.engine
    path = tmp_path / 'private'
    row = enroll(h, path, days=1)
    w = fast_workspace(h, end='2026-10-05')
    first = fast_publish(h, fast_shift(h, w, '2026-10-04T20:00:00+02:00',
                                       '2026-10-05T08:00:00+02:00')['workspace'])['publication_id']
    next_w = fast_workspace(h, start='2026-10-05')
    second = fast_publish(h, fast_shift(h, next_w, '2026-10-05T09:00:00+02:00', '2026-10-05T11:00:00+02:00',
                                        people=[h.seed['people'][1]])['workspace'])['publication_id']
    freeze_clock(monkeypatch, datetime(2026, 10, 4, 23, tzinfo=UTC))
    worker = delivery.Delivery(row)
    worker.refresh(engine)
    worker.refresh(engine)
    assert {continuity_workbook.prepare_workbook(f.read_bytes()).publication_id
            for f in path.glob('*.xlsx')} == {first, second}
    with transaction(engine, write=True) as db:
        db.get(m.Workspace, w['id']).archived_at = m.now()
    with transaction(engine) as db:
        visible = schedule.running_publications(db, row.department_id, date(2026, 10, 5),
                                                 zone=schedule.zone_of(db, row.department_id), light=True)
        assert [p.id for p in visible if isinstance(p, schedule.Running)] == [first]
        name = db.get(m.Person, h.seed['people'][1]).display_name
    worker.refresh(engine)
    offline(h, path, monkeypatch, second, [name])


def test_shortened_empty_rota_does_not_keep_a_withdrawn_duty(h, tmp_path, monkeypatch, caplog):
    engine = h.app.state.engine
    path = tmp_path / 'private'
    worker = delivery.Delivery(enroll(h, path))
    shift = fast_shift(h, fast_workspace(h), '2026-10-05T00:00:00+02:00', '2026-10-05T08:00:00+02:00')
    publication = fast_publish(h, shift['workspace'])['publication_id']
    worker.refresh(engine)
    original, = path.glob('*.xlsx')
    with transaction(engine, write=True) as db:
        db.get(m.Publication, publication).effective_until = date(2026, 10, 5)
    worker.refresh(engine)
    assert not original.exists() and caplog.records[-1].stage == 'workbook'
    freeze_clock(monkeypatch, datetime(2026, 10, 4, 23, tzinfo=UTC))
    with caplog.at_level('INFO', logger=delivery.log.name):
        worker.refresh(engine)
    checked = next(event for event in caplog.records if event.message == 'emergency_checked')
    assert checked.in_force == checked.pending == 0
    assert not list(path.glob('*.xlsx'))


def test_malformed_copy_blocks_release_but_not_revocation(h, tmp_path, caplog):
    engine = h.app.state.engine
    path = tmp_path / 'private'
    row = enroll(h, path)
    fast_publish(h, fast_shift(h, fast_workspace(h))['workspace'])
    worker = delivery.Delivery(row)
    worker.refresh(engine)
    original, = path.glob('*.xlsx')
    unsafe = path / (original.name.rsplit('_', 1)[0] + '_' + '0' * 64 + '.xlsx')
    unsafe.symlink_to(original)
    with transaction(engine, write=True) as db:
        db.get(m.Identity, row.coordinator_id).disabled = True
    worker.refresh(engine)
    assert not original.exists() and unsafe.is_symlink()
    assert any(getattr(event, 'error_code', None) == 'INVALID_COPY' and event.invalid_count == 1
               for event in caplog.records)
    with transaction(engine, write=True) as db:
        db.get(m.Identity, row.coordinator_id).disabled = False
    worker.refresh(engine)
    assert list(path.glob('*.xlsx')) == [unsafe]


@pytest.mark.parametrize('loss', ['paused', 'disabled', 'revoked', 'superseded', 'ended', 'archived'])
def test_recheck_refuses_changes_during_generation(h, tmp_path, monkeypatch, caplog, loss):
    path = tmp_path / 'private'
    row = enroll(h, path)
    engine = h.app.state.engine
    workspace = fast_workspace(h, end='2026-10-05')
    first = fast_publish(h, fast_shift(h, workspace, '2026-10-04T20:00:00+02:00',
                                       '2026-10-05T08:00:00+02:00')['workspace'])['publication_id']
    freeze_clock(monkeypatch, datetime(2026, 10, 5, 5, 59, tzinfo=UTC))
    stage = delivery.store.staged

    def changed(*args):
        with transaction(engine, write=True) as db:
            if loss == 'paused':
                db.get(m.Organisation, row.organisation_id).paused_at = m.now()
            elif loss == 'disabled':
                db.get(m.Identity, row.coordinator_id).disabled = True
            elif loss == 'revoked':
                for binding in db.scalars(select(m.RoleBinding).filter_by(identity_id=row.coordinator_id)):
                    binding.revoked = True
            elif loss == 'ended':
                freeze_clock(monkeypatch, m.now() + timedelta(minutes=1))
            elif loss == 'archived':
                db.get(m.Workspace, workspace['id']).archived_at = m.now()
            else:
                db.get(m.Publication, first).current = False
        return stage(*args)

    monkeypatch.setattr(delivery.store, 'staged', changed)
    delivery.Delivery(row).refresh(engine)
    assert caplog.records[-1].stage == ('currency' if loss in ('superseded', 'ended', 'archived') else 'authority')
    assert not list(path.glob('*.xlsx'))
    with transaction(engine) as db:
        assert not db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'schedule.export'))
