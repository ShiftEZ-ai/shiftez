#!/usr/bin/env python3
"""Restore drill: restore the newest (or a named) archive into an EMPTY scratch
database, check the migration head and sanity counts, print JSON pass/fail.

Scratch target: ROTA_DRILL_DATABASE_URL or ROTA_DRILL_DATABASE_URL_FILE. Archives:
ROTA_BACKUP_DIR by default, or name a trusted encrypted archive and set
ROTA_DRILL_GPG_HOME. The role needs BYPASSRLS to count the rotas.
Recreate the empty scratch database before each drill.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.api.settings import secret_from_env
from scripts.backup import ArchiveError, checksum_path, gpg_archive, recorded_checksum, reserve, restore, restore_verified
from scripts.backup_job import archives
from sqlalchemy.engine import make_url

COUNTED=('identities','workspaces','publications','departments','categories','programmes','operating_calendars',
         'locations','services','assignment_types','policies','audit_events','feedback_reports')

UNCOUNTED='Row security hides rows from this database role. Run the drill as a role with BYPASSRLS.'

def target_key(url):
    parsed=make_url(url);return (parsed.host,parsed.port or 5432,parsed.database)

def inspect(url):
    from sqlalchemy import create_engine, inspect as inspect_schema, text
    from apps.api.models import Base
    from apps.api.schema import supported_revision
    # Ops scripts can be newer than their base app image; its models define required tables.
    required=set(Base.metadata.tables)
    engine=create_engine(url)
    try:
        with engine.connect() as db:
            heads=list(db.scalars(text('SELECT version_num FROM alembic_version')))
            tables=set(inspect_schema(db).get_table_names())
            # Row security shortens a count without an error: such a table has no count (null), never a wrong one.
            hidden={t for t in COUNTED if t in tables and db.dialect.name=='postgresql'
                    and db.scalar(text('SELECT row_security_active(:t)'),{'t':t})}
            counts={t:None if t in hidden else db.scalar(text('SELECT count(*) FROM '+t)) for t in COUNTED if t in tables}
    finally:engine.dispose()
    expected=supported_revision()
    missing=sorted(required-tables)
    return {'migration_head':heads,'expected_head':expected,'head_ok':heads==[expected],
            'tables_ok':not missing,'missing_tables':missing,'counts':counts,
            'counts_ok':not hidden,**({'counts_note':UNCOUNTED} if hidden else {})}

def restore_encrypted(archive: Path, url: str, home: Path | None, expected: str | None):
    if home is None or not home.is_dir():
        raise ArchiveError('Set ROTA_DRILL_GPG_HOME to the restore keyring directory')
    # A pull may carry the digest in its transfer record instead of a separate file.
    marker = checksum_path(archive)
    if expected is None or marker.exists() or marker.is_symlink():
        recorded = recorded_checksum(archive)
        if recorded is None or (expected is not None and recorded != expected):
            raise ArchiveError('Encrypted archive needs a matching SHA-256 completion marker')
        expected = recorded
    with archive.open('rb') as source:
        digest = hashlib.file_digest(source, 'sha256').hexdigest()
        if digest != expected:
            raise ArchiveError('Encrypted archive checksum mismatch')
        source.seek(0)
        with TemporaryDirectory(prefix='rota-drill-') as directory:
            plaintext = Path(directory) / 'restore.dump'
            with reserve(plaintext) as output:
                gpg_archive(source, output, home)
            return {**restore_verified(plaintext, url), 'archive_sha256': digest}


def drill(archive: Path, url: str, source_url: str = '', *, gpg_home: Path | None = None,
          archive_sha256: str | None = None):
    if source_url and target_key(source_url)==target_key(url):raise ValueError('Drill target is the source database')
    started=time.monotonic()
    if archive.suffix == '.gpg':
        restored = restore_encrypted(archive, url, gpg_home, archive_sha256)
    else:
        if archive_sha256 is not None:
            raise ArchiveError('Name the encrypted archive for the supplied ciphertext checksum')
        restored = restore(archive, url, trusted_source=True)
    checks=inspect(url)
    return {'ok':checks['head_ok'] and checks['tables_ok'] and checks['counts_ok'],'archive':archive.name,'restore_seconds':round(time.monotonic()-started,1),
            'drill_at':datetime.now(timezone.utc).isoformat(),'archive_sha256':restored['archive_sha256'],
            'sessions_revoked':restored['sessions_revoked'],**checks}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive',type=Path,nargs='?',help='Default: newest rota-*.dump in ROTA_BACKUP_DIR')
    parser.add_argument('--directory',type=Path,default=os.getenv('ROTA_BACKUP_DIR'))
    parser.add_argument('--gpg-home',type=Path,default=os.getenv('ROTA_DRILL_GPG_HOME') or None)
    args=parser.parse_args()
    url=secret_from_env('ROTA_DRILL_DATABASE_URL')
    if not url:parser.error('Set ROTA_DRILL_DATABASE_URL(_FILE) to an empty scratch database')
    archive=args.archive
    if archive is None:
        found=archives(args.directory) if args.directory else []
        if not found:parser.error('No archive named and none found in ROTA_BACKUP_DIR')
        archive=found[0][1]
    try:
        result = drill(archive, url, secret_from_env('DATABASE_URL'), gpg_home=args.gpg_home,
                       archive_sha256=os.getenv('ROTA_DRILL_ARCHIVE_SHA256'))
    except ArchiveError as exc:
        result={'ok':False,'archive':archive.name,'error':str(exc)}
    except subprocess.CalledProcessError as exc:
        result={'ok':False,'archive':archive.name,'error':'database utility failed','command':exc.cmd[0],'exit':exc.returncode}
    except Exception as exc:
        result={'ok':False,'archive':archive.name,'error':type(exc).__name__}
    print(json.dumps(result))
    raise SystemExit(0 if result['ok'] else 1)
if __name__=='__main__':main()
