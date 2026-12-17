"""BE-12: structural drill success requires every table in the restored app image."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest
from sqlalchemy import Column, MetaData, String, Table, create_engine

from apps.api.models import Base
from apps.api.schema import supported_revision
from scripts import backup, backup_job, restore_drill


def database(tmp_path, names, head):
    url = 'sqlite:///' + str(tmp_path / 'synthetic.db')
    metadata = MetaData()
    for name in names:
        Table(name, metadata, Column('id', String, primary_key=True))
    versions = Table('alembic_version', metadata, Column('version_num', String))
    engine = create_engine(url)
    try:
        with engine.begin() as db:
            # sqlite3 legacy mode otherwise commits each synthetic table separately.
            db.exec_driver_sql('BEGIN')
            metadata.create_all(db)
            db.execute(versions.insert().values(version_num=head))
    finally:
        engine.dispose()
    return url


def drill(tmp_path, monkeypatch, url):
    # Inspect the real synthetic schema; archive transport is outside this structural check.
    monkeypatch.setattr(restore_drill, 'restore', lambda *args, **kwargs: {'sessions_revoked': True, 'archive_sha256': 'a' * 64})
    return restore_drill.drill(tmp_path / 'synthetic.dump', url)


def test_current_head_with_only_count_summary_tables_fails(tmp_path, monkeypatch):
    url = database(tmp_path, restore_drill.COUNTED, supported_revision())
    result = drill(tmp_path, monkeypatch, url)
    assert result['head_ok']
    assert not result['ok'] and not result['tables_ok']
    assert result['missing_tables'] == sorted(set(Base.metadata.tables) - set(restore_drill.COUNTED))
    assert set(result['counts']) == set(restore_drill.COUNTED)


@pytest.mark.parametrize('missing', sorted(set(Base.metadata.tables) - set(restore_drill.COUNTED)))
def test_each_non_counted_model_table_is_required(tmp_path, monkeypatch, missing):
    url = database(tmp_path, set(Base.metadata.tables) - {missing}, supported_revision())
    result = drill(tmp_path, monkeypatch, url)
    assert result['head_ok']
    assert not result['ok'] and not result['tables_ok']
    assert result['missing_tables'] == [missing]


def test_complete_migrated_schema_passes_with_small_count_summary(h, tmp_path, monkeypatch):
    result = drill(tmp_path, monkeypatch, h.settings.database_url)
    assert result['ok'] and result['head_ok'] and result['tables_ok']
    assert result['missing_tables'] == []
    assert set(result['counts']) == set(restore_drill.COUNTED)
    assert result['counts']['identities'] > 0


@pytest.mark.parametrize('missing', [False, True])
def test_required_schema_comes_from_restored_images_own_models(tmp_path, monkeypatch, missing):
    from apps.api import schema
    metadata = MetaData()
    for name in ('identities', 'image_evidence'):
        Table(name, metadata, Column('id', String, primary_key=True))
    monkeypatch.setattr(Base, 'metadata', metadata)
    monkeypatch.setattr(schema, 'supported_revision', lambda: 'older_image_head')
    url = database(tmp_path, {'identities'} if missing else set(metadata.tables), 'older_image_head')
    result = drill(tmp_path, monkeypatch, url)
    assert result['head_ok'] and result['expected_head'] == 'older_image_head'
    assert result['ok'] is not missing and result['tables_ok'] is not missing
    assert result['missing_tables'] == (['image_evidence'] if missing else [])
    assert result['counts'] == {'identities': 0}


def test_synthetic_schema_creation_batches_ddl_in_one_transaction(tmp_path, monkeypatch):
    from sqlalchemy import event
    statements = []
    raw_create_engine = create_engine

    def traced_engine(url):
        engine = raw_create_engine(url)
        event.listen(engine, 'connect', lambda connection, _: connection.set_trace_callback(statements.append))
        return engine

    monkeypatch.setattr(__name__ + '.create_engine', traced_engine)
    database(tmp_path, {'synthetic_one', 'synthetic_two'}, 'synthetic_head')
    assert [sql for sql in statements if sql in ('BEGIN', 'COMMIT', 'ROLLBACK')] == ['BEGIN', 'COMMIT']
    ddl = [i for i, sql in enumerate(statements) if sql.lstrip().upper().startswith('CREATE TABLE')]
    inserted = [i for i, sql in enumerate(statements) if sql.lstrip().upper().startswith('INSERT INTO ALEMBIC_VERSION')]
    assert len(ddl) == 3 and len(inserted) == 1
    assert statements.index('BEGIN') < min(ddl) <= max(ddl) < inserted[0] < statements.index('COMMIT')


def test_encrypted_restore_drill_round_trip_and_record(h, tmp_path, monkeypatch, capsys):
    with TemporaryDirectory(prefix='rota-gpg-') as gnupg:
        secret_home = Path(gnupg) / 'secret'
        public_home = Path(gnupg) / 'public'
        secret_home.mkdir(mode=0o700)
        public_home.mkdir(mode=0o700)
        monkeypatch.setenv('GNUPGHOME', str(secret_home))
        gpg = ['gpg', '--batch', '--no-options', '--homedir', str(secret_home)]
        try:
            subprocess.run([*gpg, '--pinentry-mode', 'loopback', '--passphrase', '', '--quick-generate-key',
                            'Synthetic backup key', 'future-default', 'default', '0'],
                           capture_output=True, check=True, timeout=30)
            listing = subprocess.check_output([*gpg, '--with-colons', '--list-keys'], text=True, timeout=10)
            primary, fingerprint = [line.split(':')[9] for line in listing.splitlines() if line.startswith('fpr:')]
            public_key = subprocess.check_output([*gpg, '--export', primary], timeout=10)
            subprocess.run(['gpg', '--batch', '--no-options', '--homedir', str(public_home), '--import'],
                           input=public_key, capture_output=True, check=True, timeout=10)

            local = tmp_path / 'rota-20260926T020000Z.dump'
            manifest = backup.backup(h.settings.database_url, local)
            spool = tmp_path / 'spool'
            # The primary can sign only. Unforced GPG silently selects its encryption subkey.
            with pytest.raises(backup.ArchiveError, match='recipient'):
                backup_job.publish_offhost(local, spool, public_home, primary, (1, 0, 0))
            assert not list(spool.iterdir())
            archive = spool / backup_job.publish_offhost(local, spool, public_home, fingerprint, (1, 0, 0))
            target = 'sqlite:///' + str(tmp_path / 'restored.db')
            monkeypatch.setenv('ROTA_DRILL_DATABASE_URL', target)
            monkeypatch.delenv('ROTA_DRILL_DATABASE_URL_FILE', raising=False)
            monkeypatch.setenv('ROTA_DRILL_GPG_HOME', str(secret_home))
            monkeypatch.delenv('ROTA_DRILL_ARCHIVE_SHA256', raising=False)
            monkeypatch.setenv('DATABASE_URL', h.settings.database_url)
            monkeypatch.delenv('DATABASE_URL_FILE', raising=False)
            monkeypatch.setattr(sys, 'argv', ['restore_drill', str(archive)])
            with pytest.raises(SystemExit) as exit_info:
                restore_drill.main()
            assert exit_info.value.code == 0
            result = json.loads(capsys.readouterr().out)
            assert result['ok'] and result['sessions_revoked'] and result['tables_ok']
            assert result['archive'] == archive.name
            assert result['archive_sha256'] == backup.sha256(archive) != manifest['sha256']
            assert datetime.fromisoformat(result['drill_at']).utcoffset() == timedelta(0)
            assert result['migration_head'] == [supported_revision()] and result['counts']['identities'] > 0

            with pytest.raises(FileExistsError):
                restore_drill.drill(archive, target, gpg_home=secret_home)
            expected = result['archive_sha256']
            with pytest.raises(backup.ArchiveError, match='completion marker'):
                restore_drill.drill(archive, target, gpg_home=secret_home, archive_sha256='0' * 64)
            backup.checksum_path(archive).unlink()
            with pytest.raises(backup.ArchiveError, match='completion marker'):
                restore_drill.drill(archive, target, gpg_home=secret_home)
            second = 'sqlite:///' + str(tmp_path / 'second.db')
            pulled = restore_drill.drill(archive, second, gpg_home=secret_home, archive_sha256=expected)
            assert pulled['ok'] and pulled['archive_sha256'] == expected
            archive.chmod(0o600)
            with archive.open('ab') as output:
                output.write(b'tampered')
            unused_target = tmp_path / 'unused.db'
            with pytest.raises(backup.ArchiveError, match='checksum mismatch'):
                restore_drill.drill(archive, 'sqlite:///' + str(unused_target), gpg_home=secret_home,
                                    archive_sha256=expected)
            assert not unused_target.exists()
        finally:
            subprocess.run(['gpgconf', '--homedir', str(secret_home), '--kill', 'gpg-agent'], check=True, timeout=10)
