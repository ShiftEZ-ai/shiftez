"""Synthetic private destination, with the same permissions as the worker volume."""

from datetime import UTC, date, datetime, timedelta
import json
import os

import pytest

from apps.worker import emergency_delivery as delivery, emergency_directory as store
from packages.contracts.schemas import ScheduleExportPublished

NOW = datetime(2026, 10, 4, 9, tzinfo=UTC)
SOURCE = ScheduleExportPublished(kind='published', id='10000000-0000-4000-8000-000000000004',
                                 sequence=3, current=True, in_force_until=date(2026, 10, 11))
KEY = store.version_key(NOW.date(), SOURCE)


def config(path):
    return dict(organisation_id='10000000-0000-4000-8000-000000000001',
                department_id='10000000-0000-4000-8000-000000000002',
                coordinator_id='10000000-0000-4000-8000-000000000003',
                directory=str(path), reader_gid=os.getegid())


def provision(path, **changes):
    row, = store.destinations(json.dumps([{**config(path), **changes}]))
    path.mkdir()
    path.chmod(0o2750)
    marker = path / '.rota-scope'
    marker.write_bytes(row.marker)
    marker.chmod(0o440)
    return row


def test_default_is_off_and_rows_rotate_at_most_once_per_minute(tmp_path, monkeypatch):
    monkeypatch.delenv('ROTA_EMERGENCY_DIRECTORIES', raising=False)
    assert not delivery.configured()
    a = config(tmp_path / 'a')
    b = {**config(tmp_path / 'b'), 'department_id': SOURCE.id, 'reader_gid': a['reader_gid'] + 1}
    monkeypatch.setenv('ROTA_EMERGENCY_DIRECTORIES', json.dumps([a, b]))
    queue = delivery.configured()
    called = []
    monkeypatch.setattr(delivery.Delivery, 'refresh', lambda self, engine: called.append(self.row.directory))
    monkeypatch.setattr(delivery, 'time', type('Time', (), {'monotonic': lambda: next(instants)}))
    instants = iter((0, 1, 2, 59, 60))
    for _ in range(5):
        delivery.tick(None, queue)
    assert called == [a['directory'], b['directory'], a['directory']]


@pytest.mark.parametrize('changes', [
    {'directory': 'private'}, {'directory': '/a/../b'}, {'directory': '/'}, {'directory': '//private'},
    {'directory': '/a//b'}, {'coordinator_id': ''}, {'organisation_id': None}, {'department_id': 'unknown'},
    {'refresh_minutes': 0}, {'retain_hours': 1}, {'reader_gid': True}, {'days': 15}, {'unknown': 'private'},
])
def test_invalid_enrollment_fails_closed_without_echoing_inputs(tmp_path, changes):
    with pytest.raises(ValueError, match='row 1') as exc:
        store.destinations(json.dumps([{**config(tmp_path), **changes}]))
    assert 'private' not in str(exc.value) and str(tmp_path) not in str(exc.value)


@pytest.mark.parametrize('raw', ['null', '', '[{"directory":"one","directory":"two"}]', '[{}]', '[] trailing'])
def test_bad_or_ambiguous_json_is_refused(raw):
    with pytest.raises(ValueError, match='ROTA_EMERGENCY_DIRECTORIES'):
        store.destinations(raw)


def test_overlapping_enrollments_are_rejected(tmp_path):
    row = config(tmp_path / 'one')
    other = {**config(tmp_path / 'two'), 'department_id': SOURCE.id, 'reader_gid': row['reader_gid'] + 1}
    for key in ('directory', 'department_id', 'reader_gid'):
        with pytest.raises(ValueError, match='overlapping'):
            store.destinations(json.dumps([row, {**other, key: row[key]}]))
    child = {**other, 'directory': str(tmp_path / 'one' / 'two')}
    for rows in ([row, child], [child, row]):
        with pytest.raises(ValueError, match='overlapping'):
            store.destinations(json.dumps(rows))


def test_private_provisioning_and_lock_are_mandatory(tmp_path):
    path = tmp_path / 'private'
    row = provision(path)
    alias = tmp_path / 'alias'
    alias.symlink_to(tmp_path, target_is_directory=True)
    marker = path / '.rota-scope'
    with store.locked(row), pytest.raises(BlockingIOError), store.locked(row):
        pytest.fail()
    for invalid in (dict(department_id=SOURCE.id), dict(organisation_id=SOURCE.id), dict(coordinator_id=SOURCE.id),
                    dict(reader_gid=row.reader_gid + 1), dict(directory=str(alias / 'private')),
                    dict(directory=str(tmp_path / 'missing'))):
        with pytest.raises(OSError), store.locked(row.model_copy(update=invalid)):
            pytest.fail()
    path.chmod(0o2755)
    with pytest.raises(PermissionError), store.locked(row):
        pytest.fail()
    path.chmod(0o2750)
    marker.rename(path / 'other')
    marker.symlink_to(path / 'other')
    with pytest.raises(OSError), store.locked(row):
        pytest.fail()


def test_atomic_no_clobber_and_expiry_only_for_intact_worker_files(tmp_path):
    path = tmp_path / 'private'
    row = provision(path)
    human = path / 'working.xlsx'
    human.write_bytes(b'human')
    with store.locked(row) as directory:
        with pytest.raises(RuntimeError), store.staged(directory, row, KEY, NOW, b'aborted'):
            assert set(os.listdir(directory)) == {'.rota-scope', human.name}
            raise RuntimeError('audit failed')
        with store.staged(directory, row, KEY, NOW, b'published'):
            assert len(os.listdir(directory)) == 2
        (copy,), invalid = store.inventory(directory, row, NOW)
        assert not invalid
        original = path / copy.name
        before = original.stat()
        with pytest.raises(FileExistsError), store.staged(directory, row, KEY, NOW, b'published'):
            pass
        assert original.stat().st_ino == before.st_ino and original.read_bytes() == b'published'
        assert before.st_mode & 0o7777 == 0o440
        assert store.inventory(directory, row, NOW + timedelta(hours=24)) == ([], 0)
        assert not original.exists() and human.read_bytes() == b'human'
        original.write_bytes(b'edited')
        original.chmod(0o440)
        with store.staged(directory, row, KEY, NOW, b'intact'):
            pass
        assert store.inventory(directory, row, NOW + timedelta(days=3)) == ([], 1)
        assert list(path.glob('rota_*.xlsx')) == [original]
        assert original.read_bytes() == b'edited'


def test_failure_log_names_stage_and_scope_without_path_or_exception(tmp_path, caplog):
    row, = store.destinations(json.dumps([config(tmp_path / 'sensitive')]))
    delivery.Delivery(row).refresh(None)
    event, = caplog.records
    assert (event.message, event.stage, event.department_id) == ('emergency_delivery_failed', 'directory', row.department_id)
    assert 'sensitive' not in str(vars(event)) and event.exc_info is None


def test_expected_writer_deferral_is_reported_without_delivery_or_failure(tmp_path, monkeypatch, caplog):
    row = provision(tmp_path / 'private')

    def defer(*args):
        raise delivery.DatabaseWriteDeferred()

    monkeypatch.setattr(delivery, 'organisation_engine', defer)
    with caplog.at_level('INFO', logger=delivery.log.name):
        delivery.Delivery(row).refresh(None)
    event, = caplog.records
    assert (event.message, event.department_id) == ('emergency_delivery_deferred', row.department_id)
    assert not list((tmp_path / 'private').glob('*.xlsx'))
