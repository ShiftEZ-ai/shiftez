"""Retrieve real published workbooks with the API, database and renderer unavailable."""

from datetime import timedelta
import json
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import continuity, continuity_workbook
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


@pytest.mark.parametrize('loss', ['paused', 'disabled', 'revoked', 'superseded'])
def test_recheck_refuses_changes_during_generation(h, tmp_path, monkeypatch, caplog, loss):
    path = tmp_path / 'private'
    row = enroll(h, path)
    engine = h.app.state.engine
    first = fast_publish(h, fast_shift(h, fast_workspace(h))['workspace'])['publication_id']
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
            else:
                db.get(m.Publication, first).current = False
        return stage(*args)

    monkeypatch.setattr(delivery.store, 'staged', changed)
    delivery.Delivery(row).refresh(engine)
    assert caplog.records[-1].stage == ('currency' if loss == 'superseded' else 'authority')
    assert not list(path.glob('*.xlsx'))
    with transaction(engine) as db:
        assert not db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'schedule.export'))
