"""Worker-only publication store on an independently provisioned private Linux volume."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from apps.api.services.score_check_parser import MAX_FILE_BYTES
from packages.contracts.schemas import ID


class Destination(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    organisation_id: ID
    department_id: ID
    coordinator_id: ID
    directory: str
    reader_gid: int = Field(ge=1)
    days: int = Field(default=7, ge=1, le=14)
    refresh_minutes: int = Field(default=60, ge=15, le=720)
    retain_hours: int = Field(default=24, ge=1, le=168)

    @property
    def marker(self):
        return f'{self.organisation_id} {self.department_id} {self.coordinator_id}\n'.encode()


def _unique_keys(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError('duplicate field')
    return values


def destinations(raw):
    error = 'Invalid ROTA_EMERGENCY_DIRECTORIES'
    try:
        rows = json.loads(raw, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        raise ValueError(f'{error}: expected JSON with unique keys') from None
    if not isinstance(rows, list) or len(rows) > 16:
        raise ValueError(f'{error}: expected an array of at most 16 entries')
    result = []
    for index, data in enumerate(rows):
        label = f'{error} row {index + 1}'
        try:
            row = Destination.model_validate(data)
        except ValidationError as exc:
            issue = exc.errors(include_input=False)[0]
            field = next((key for key in issue['loc'] if key in Destination.model_fields), 'row')
            raise ValueError(f"{label}: {field} {issue['type']}") from None
        path = Path(row.directory)
        if (not path.is_absolute() or path.anchor != '/' or path == Path('/') or '..' in path.parts
                or str(path) != row.directory or '\0' in row.directory):
            raise ValueError(f'{label}: expected a canonical absolute directory')
        if row.retain_hours * 60 <= row.refresh_minutes:
            raise ValueError(f'{label}: retention must exceed refresh interval')
        for prior in result:
            other = Path(prior.directory)
            if (path.is_relative_to(other) or other.is_relative_to(path)
                    or prior.department_id == row.department_id or prior.reader_gid == row.reader_gid):
                raise ValueError(f'{label}: overlapping directory, department or reader group')
        result.append(row)
    return tuple(result)


def _check_file(fd, row, *, links):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o440
            or info.st_uid != os.geteuid() or info.st_gid != row.reader_gid
            or info.st_nlink != links or info.st_size > MAX_FILE_BYTES
            or 'system.posix_acl_access' in os.listxattr(fd)):
        raise PermissionError('unsafe file')


def _read(directory, name, row, size):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as file:
        _check_file(fd, row, links=1)
        return file.read(size + 1)


def verify(directory, row):
    info = os.fstat(directory)
    if (info.st_uid != os.geteuid() or info.st_gid != row.reader_gid
            or stat.S_IMODE(info.st_mode) != 0o2750
            or any(key.startswith('system.posix_acl_') for key in os.listxattr(directory))
            or _read(directory, '.rota-scope', row, len(row.marker)) != row.marker):
        raise PermissionError('unsafe or mismatched destination')


@contextmanager
def locked(row):
    import fcntl

    # Walk one component at a time. Use only this pinned directory descriptor thereafter.
    fd = os.open('/', os.O_DIRECTORY | os.O_RDONLY)
    try:
        for part in Path(row.directory).parts[1:]:
            child = os.open(part, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        verify(fd, row)
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Copy:
    name: str
    version: str
    issued: datetime


def version_key(first, source):
    return f'{first}_{source.in_force_until}_v{source.sequence}_{source.id}'


_NAME = re.compile(
    r'rota_(?P<version>\d{4}-\d\d-\d\d_\d{4}-\d\d-\d\d_v\d+_[0-9a-f-]{36})_'
    r'(?P<issued>\d{8}T\d{6}Z)_(?P<digest>[a-f0-9]{64})\.xlsx'
)


def _digest(row, stem, body):
    digest = sha256(row.marker + stem.encode())
    digest.update(body)
    return digest.hexdigest()


def retire(directory, copies):
    for copy in copies:
        os.unlink(copy.name, dir_fd=directory)
    if copies:
        os.fsync(directory)


def inventory(directory, row, now):
    """Keep expiry independent of DB availability. Only retire intact, scope-bound originals."""
    copies, expired = [], []
    invalid = 0
    for name in os.listdir(directory):
        match = _NAME.fullmatch(name)
        if not match:
            continue
        try:
            body = _read(directory, name, row, MAX_FILE_BYTES)
            issued = datetime.strptime(match['issued'], '%Y%m%dT%H%M%SZ').replace(tzinfo=UTC)
            if issued > now or _digest(row, name.rsplit('_', 1)[0], body) != match['digest']:
                raise ValueError('invalid emergency copy')
        except (OSError, ValueError):
            invalid += 1
            continue
        target = expired if now - issued >= timedelta(hours=row.retain_hours) else copies
        target.append(Copy(name, match['version'], issued))
    retire(directory, expired)
    return copies, invalid


@contextmanager
def staged(directory, row, version, now, body):
    """An unnamed inode leaves no partial or orphan file, even on worker death."""
    if not 0 < len(body) <= MAX_FILE_BYTES:
        raise ValueError('invalid workbook size')
    stem = f'rota_{version}_{now:%Y%m%dT%H%M%SZ}'
    name = f'{stem}_{_digest(row, stem, body)}.xlsx'
    fd = os.open('.', os.O_WRONLY | os.O_TMPFILE, 0o440, dir_fd=directory)
    with os.fdopen(fd, 'wb') as file:
        _check_file(fd, row, links=0)
        file.write(body)
        file.flush()
        os.fsync(fd)
        yield  # Recheck authority and commit the export audit before making the file visible.
        verify(directory, row)
        os.link(f'/proc/self/fd/{fd}', name, dst_dir_fd=directory, follow_symlinks=True)
        os.fsync(directory)
