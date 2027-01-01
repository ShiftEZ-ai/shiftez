"""Small facts read from inside a publication, kept per process so that later reads need not open it again.

A publication's snapshot and check never change (the database refuses it), so a kept fact never expires; the number
of entries is bounded. Nothing here decides who may see a publication: callers pass publications their reader may see."""
import json
from collections import OrderedDict
from threading import Lock
from uuid import UUID
from weakref import ref

_LIMIT = 4096
_publication_facts: OrderedDict = OrderedDict()
_LOCK = Lock()
_OVERSIZE = object()


def _held(db, publications, fact):
    engine = ref(db.get_bind().engine)
    keys = {p.id: (engine, p.department_id, p.id, fact) for p in publications}
    found = {}
    with _LOCK:
        for pid, key in keys.items():
            if key in _publication_facts:
                found[pid] = _publication_facts[key]
                if found[pid] is not _OVERSIZE:
                    _publication_facts.move_to_end(key)
    return keys, found


def _keep(keys, values):
    with _LOCK:
        for key in [key for key in _publication_facts if key[0]() is None]:
            del _publication_facts[key]
        for pid, value in values.items():
            key = keys[pid]
            if value is _OVERSIZE:
                # A hint saves encoding only. Use spare space or replace another hint.
                if len(_publication_facts) >= _LIMIT:
                    if next(iter(_publication_facts.values())) is not _OVERSIZE:
                        continue
                    _publication_facts.popitem(last=False)
                _publication_facts[key] = value
                _publication_facts.move_to_end(key, last=False)
            else:
                _publication_facts[key] = value
        while len(_publication_facts) > _LIMIT:
            _publication_facts.popitem(last=False)


def _one(db, publication, fact, read):
    keys, found = _held(db, [publication], fact)
    if publication.id not in found:
        found[publication.id] = read()
        _keep(keys, found)
    return found[publication.id]


def _normalize_valid(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return False


def _facts_from_validation(validation):
    """Total normalizer for (issued_valid, issued_score) from any stored validation JSON shape."""
    if not isinstance(validation, dict):
        return False, None
    valid = _normalize_valid(validation.get('valid'))
    if validation.get('scope'):
        return valid, None
    score = validation.get('score')
    if not isinstance(score, dict) or score.get('score') is None:
        return valid, None
    if 'coverage' in validation:
        coverage = validation['coverage']
        if not isinstance(coverage, list) or not any(
            isinstance(row, dict) and row.get('status') not in {'cancelled', 'closed'}
            for row in coverage
        ):
            return valid, None
    return valid, score['score']


def _read_issued_valid(db, publication):
    from sqlalchemy import JSON, case, cast, null, select
    from sqlalchemy.inspection import inspect
    from apps.api import models as m
    from apps.api.snapshots import holds_escaped_nul

    state = inspect(publication, raiseerr=False)
    if state is not None and 'validation' not in state.unloaded:
        return _facts_from_validation(publication.validation)[0]
    P = m.Publication
    pg = db.get_bind().dialect.name == 'postgresql'
    escaped = holds_escaped_nul(db, P.validation)
    valid_col = case((~escaped, P.validation['valid']), else_=cast(null(), JSON)) if pg else P.validation['valid']
    scope = (P.id == publication.id, P.department_id == publication.department_id)
    row = db.execute(select(escaped, valid_col).where(*scope)).first()
    if row is None:
        return None
    has_nul, valid = row
    if has_nul:
        return _facts_from_validation(db.scalar(select(P.validation).where(*scope)))[0]
    return _normalize_valid(valid)


def _read_issued_score(db, publication):
    from sqlalchemy import JSON, case, cast, column, exists, false, func, literal, null, or_, select
    from sqlalchemy.inspection import inspect
    from apps.api import models as m
    from apps.api.snapshots import holds_escaped_nul

    state = inspect(publication, raiseerr=False)
    if state is not None and 'validation' not in state.unloaded:
        return _facts_from_validation(publication.validation)[1]
    P = m.Publication
    pg = db.get_bind().dialect.name == 'postgresql'
    escaped = holds_escaped_nul(db, P.validation)
    scope = (P.id == publication.id, P.department_id == publication.department_id)
    if pg:
        score_col = case((~escaped, P.validation['score']['score']), else_=cast(null(), JSON))
        scope_col = case((~escaped, P.validation['scope']), else_=cast(null(), JSON))
        has_cov_col = case((~escaped, func.json_typeof(P.validation['coverage']).is_not(None)), else_=false())
        cov_arr = case(
            (escaped, literal([], JSON)),
            (func.json_typeof(P.validation['coverage']) == 'array', P.validation['coverage']),
            else_=literal([], JSON),
        )
        elem = func.json_array_elements(cov_arr).table_valued(
            column('value', JSON), joins_implicitly=True,
        ).alias('cov_row')
        is_obj = func.json_typeof(elem.c.value) == 'object'
        status_text = elem.c.value['status'].as_string()
    else:
        score_col = P.validation['score']['score']
        scope_col = P.validation['scope']
        has_cov_col = func.json_type(P.validation, '$.coverage').is_not(None)
        cov_arr = case(
            (func.json_type(P.validation, '$.coverage') == 'array', func.json_extract(P.validation, '$.coverage')),
            else_=literal('[]'),
        )
        elem = func.json_each(cov_arr).table_valued(
            column('value', JSON), column('type'), joins_implicitly=True,
        ).alias('cov_row')
        is_obj = elem.c.type == 'object'
        status_text = case((is_obj, func.json_extract(elem.c.value, '$.status')))
    has_active_col = exists(
        select(literal(1)).select_from(elem).correlate(P).where(
            is_obj,
            or_(status_text.is_(None), status_text.notin_(('cancelled', 'closed'))),
        )
    )
    row = db.execute(
        select(escaped, score_col, scope_col, has_cov_col, has_active_col).select_from(P).where(*scope)
    ).first()
    if row is None:
        return None
    has_nul, score_value, check_scope, has_cov, has_active = row
    if has_nul:
        return _facts_from_validation(db.scalar(select(P.validation).where(*scope)))[1]
    if check_scope or score_value is None:
        return None
    if has_cov and not has_active:
        return None
    return score_value


def issued_counts(db, publication):
    """The counts of the check it was issued with."""
    from packages.domain.rota_summary import rota_summary
    return dict(_one(db, publication, 'issued_counts', lambda: rota_summary(publication.validation)['issued_counts']))


def issued_valid(db, publication):
    return _one(db, publication, 'issued_valid', lambda: _read_issued_valid(db, publication))


def issued_score(db, publication):
    """The numeric schedule score of the check it was issued with, without loading the full validation blob."""
    return _one(db, publication, 'issued_score', lambda: _read_issued_score(db, publication))


# At most 64 MiB of personal duty payloads across the existing shared fact limit.
_CALENDAR_BYTES = 64 * 1024 * 1024 // _LIMIT


def _calendar_payload(shifts, ids):
    # Stop encoding an oversized rota as soon as it exceeds the per-entry budget.
    payload = bytearray()
    for part in json.JSONEncoder(separators=(',', ':'), default=str).iterencode((shifts, ids)):
        if len(payload) + len(part) > _CALENDAR_BYTES:
            return None
        payload.extend(part.encode('ascii'))
    return bytes(payload)


def calendar_duties(db, publications, person_id, zone, read):
    """Keep small amended duty sets before any running, effective-end or qualification filters.

    A publication is immutable, but legacy replacement cutoffs can depend on the organisation's
    fallback zone. Only reuse facts in bound reads. Never retain a draft or a rolled-back publication.
    """
    organisation = db.info.get('rota_organisation_id')
    amended = [p for p in publications if p.calendar_lineage and p.supersedes_id]
    if not amended or not organisation or db.connection().info.get('rota_write'):
        return read(db, publications, person_id, zone)[0]
    fact = ('calendar', ref(db.get_bind().engine.pool), organisation, person_id, zone)
    keys, held = _held(db, amended, fact)
    # Bytes bound memory and give each reader fresh rows, including nested participants.
    result = {}
    for pid, payload in held.items():
        if payload is _OVERSIZE:
            continue
        shifts, ids = json.loads(payload)
        result[pid] = shifts, {key: UUID(value) for key, value in ids.items()}
    missing = [p for p in publications if p.id not in result]
    if missing:
        issued, complete = read(db, missing, person_id, zone)
        result.update(issued)
        # Only a complete, immutable history can be known to stay over budget.
        keep = {pid: _calendar_payload(*issued[pid]) or _OVERSIZE
                for pid in complete.intersection(keys) if pid not in held}
        if keep:
            _keep(keys, keep)
    return result
