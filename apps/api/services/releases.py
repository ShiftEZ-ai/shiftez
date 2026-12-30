"""Release notes for every organisation, and how far each optional feature is rolled out.

Both are platform data. Anyone signed in reads the published notes of the versions that run here; only the Developer
role writes notes or moves a rollout. feature_flags.py decides what a rollout means for one organisation.
"""
import logging
from datetime import UTC
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.db import transaction
from apps.api.errors import require
from apps.api.serialization import json_value, record
from apps.api.version import __version__
from packages.contracts import schemas as s

from .audit_log import record_event
from .common import expected
from .feature_flags import reaches
from .platform_cursor import decode as decode_cursor
from .platform_cursor import encode as encode_cursor

log = logging.getLogger("rota.api")
BUNDLE_PATH = Path(__file__).resolve().parents[3] / "packages/contracts/release_notes.json"


def _order(version):
    return tuple(map(int, version.split(".")))


def _utc(value):
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def load_bundled_notes(bundle_path=None):
    """Read and validate bundled release notes from local disk (no network)."""
    path = Path(bundle_path) if bundle_path is not None else BUNDLE_PATH
    if not path.exists():
        if bundle_path is None:
            log.warning("release_notes_bundle_missing", extra={"path": str(path)})
        return []
    bundle = s.ReleaseNotesBundle.model_validate_json(path.read_text(encoding="utf-8"))
    return sorted(bundle.releases, key=lambda entry: _order(entry.version))


def latest_published_version_from(versions, *, current_version=None):
    """Highest published release note version that runs here (<= current_version), or None."""
    running = _order(current_version or __version__)
    eligible = [v for v in versions if _order(v) <= running]
    return max(eligible, key=_order, default=None)


def latest_published_version(db, *, current_version=None):
    """Highest published release note version that runs here (<= current_version), or None."""
    versions = db.scalars(select(m.ReleaseNote.version).where(m.ReleaseNote.published.is_(True)))
    return latest_published_version_from(versions, current_version=current_version)


def _entry_matches_row(row, entry, items):
    return (row.title == entry.title and row.summary == entry.summary and row.items == items
            and bool(row.published) is True and _utc(row.published_at) == _utc(entry.published_at))


def _partition_bundle(current_version, bundle_path):
    running = _order(current_version or __version__)
    all_entries = load_bundled_notes(bundle_path)
    eligible = [entry for entry in all_entries if _order(entry.version) <= running]
    return eligible, len(all_entries) - len(eligible)


def _existing_by_version(db, eligible):
    return {row.version: row for row in db.scalars(
        select(m.ReleaseNote).where(m.ReleaseNote.version.in_([e.version for e in eligible])))}


def sync_bundled_notes(db, *, current_version=None, bundle_path=None):
    """Idempotently upsert bundled release notes <= current_version while preserving Developer overrides."""
    eligible, skipped_upcoming = _partition_bundle(current_version, bundle_path)
    counts = {"created": 0, "updated": 0, "unchanged": 0, "preserved": 0, "skipped_upcoming": skipped_upcoming}
    if not eligible:
        return counts
    existing, now = _existing_by_version(db, eligible), m.now()
    for entry in eligible:
        items, row = [item.model_dump() for item in entry.items], existing.get(entry.version)
        if row is None:
            db.add(m.ReleaseNote(version=entry.version, title=entry.title, summary=entry.summary, items=items,
                                 published=True, published_at=entry.published_at, updated_by=None, updated_at=now))
            counts["created"] += 1
        elif row.updated_by is not None:  # In-app Developer saves always record updated_by; never overwrite them.
            counts["preserved"] += 1
        elif _entry_matches_row(row, entry, items):
            counts["unchanged"] += 1
        else:
            row.title, row.summary, row.items = entry.title, entry.summary, items
            row.published, row.published_at, row.updated_at = True, entry.published_at, now
            row.revision += 1
            counts["updated"] += 1
    if counts["created"] or counts["updated"]:
        db.flush()
    return counts


def sync_bundled_notes_for_engine(engine, *, current_version=None, bundle_path=None):
    """Fast engine wrapper: a single read-only query when already synced, write transaction only on diff."""
    eligible, skipped_upcoming = _partition_bundle(current_version, bundle_path)
    if not eligible:
        return {"created": 0, "updated": 0, "unchanged": 0, "preserved": 0, "skipped_upcoming": skipped_upcoming}
    with transaction(engine) as db:
        existing = _existing_by_version(db, eligible)
        unchanged = preserved = 0
        needs_write = False
        for entry in eligible:
            row = existing.get(entry.version)
            if row is None or (row.updated_by is None and not _entry_matches_row(row, entry, [i.model_dump() for i in entry.items])):
                needs_write = True
                break
            preserved += row.updated_by is not None
            unchanged += row.updated_by is None
        if not needs_write:
            return {"created": 0, "updated": 0, "unchanged": unchanged, "preserved": preserved, "skipped_upcoming": skipped_upcoming}
    for attempt in range(2):
        try:
            with transaction(engine, write=True) as db:
                return sync_bundled_notes(db, current_version=current_version, bundle_path=bundle_path)
        except IntegrityError:
            if attempt == 1:
                raise


def _can_manage(actor):
    return actor.agent_grant_id is None and actor.permits(*s.PERMISSIONS["releases.manage"])


def _require_manager(actor):
    require(actor.agent_grant_id is None, "FORBIDDEN", "Your current role does not permit this action", 403)
    require_role(actor, *s.PERMISSIONS["releases.manage"])


def _note(row):
    return {**record(row, exclude=("created_at", "updated_by", "published")),
            "published_at": json_value(row.published_at) if row.published else None,
            "upcoming": _order(row.version) > _order(__version__)}


def listing(db, actor):
    """Newest version first. Notes written ahead of an update stay with their writers until that version runs here."""
    manager = _can_manage(actor)
    query = select(m.ReleaseNote)
    if not manager:
        query = query.where(m.ReleaseNote.published)
    notes = sorted(map(_note, db.scalars(query)), key=lambda note: _order(note["version"]), reverse=True)
    return {"version": __version__, "can_manage": manager,
            "releases": [note for note in notes if manager or not note["upcoming"]]}


def _save(db, actor, model, key, ident, value, values):
    """Write one row at the revision its editor read; None says the editor saw no row. Returns it with what it held."""
    column = getattr(model, key)
    row = db.scalar(select(model).where(column == ident).with_for_update())
    if row is None:
        require(value.expected_revision is None, "NOT_FOUND", "This record no longer exists", 404)
        row, previous = model(**{key: ident}), None
        db.add(row)
    else:
        expected(row, value.expected_revision or 0)  # first notes for a version that has some already are stale too
        previous = {name: getattr(row, name) for name in values}
        row.revision += 1
    for name, new in values.items():
        setattr(row, name, new)
    row.updated_by, row.updated_at = actor.identity_id, m.now()
    db.flush()
    return row, previous


def save_note(db, actor, version, value, correlation_id):
    _require_manager(actor)
    stored = db.scalar(select(m.ReleaseNote.published_at).where(m.ReleaseNote.version == version))
    row, previous = _save(db, actor, m.ReleaseNote, "version", version, value, {
        "title": value.title, "summary": value.summary, "items": [item.model_dump() for item in value.items],
        "published": value.published, "published_at": stored or (m.now() if value.published else None)})
    was = bool(previous and previous["published"])
    record_event(db, actor, "release_note.update", target_id=row.id, target_label=version, correlation_id=correlation_id,
                 reason=f"{'Published' if value.published else 'Saved a draft of'} {version}",
                 changes={"title": (previous and previous["title"], row.title),
                          "summary": (previous and previous["summary"] or None, row.summary or None), "published": (was, value.published),
                          "items": (len(previous["items"]) if previous else None, len(row.items))})
    return _note(row)


def organisations(db):
    """Every organisation by id and name, for the Developer role's rollout choices only."""
    return [{"id": ident, "name": name} for ident, name in db.execute(
        select(m.Organisation.id, m.Organisation.name).order_by(m.Organisation.name, m.Organisation.id))]


def _rollout(row, everyone):
    return {**record(row, exclude=("created_at", "updated_by")), "reached": sum(reaches(row, o["id"]) for o in everyone)}


def _organisation_selector(db, *, search='', cursor=None, limit=None, settings=None):
    search = (search or '').strip()
    require(len(search) <= s.PLATFORM_ORGANISATION_LIMITS['max_search'], 'SEARCH_TOO_LONG', 'Search is too long', 422)
    limit = limit or (s.PLATFORM_ORGANISATION_LIMITS['page'] if settings else s.PLATFORM_ORGANISATION_LIMITS['rows'])
    maximum = s.PLATFORM_ORGANISATION_LIMITS['page'] if settings else s.PLATFORM_ORGANISATION_LIMITS['rows']
    require(1 <= limit <= maximum, 'INVALID_LIMIT', 'Page size is out of range', 422)
    O = m.Organisation
    query = select(O.id, O.name)
    if search:
        query = query.where(func.lower(O.name).contains(search.casefold()))
    bound = decode_cursor(cursor, kind='rollout-organisations', search=search.casefold(), settings=settings)
    if bound:
        last_name, last_id = bound
        query = query.where(or_(func.lower(O.name) > last_name,
                                (func.lower(O.name) == last_name) & (O.id > last_id)))
    rows = list(db.execute(query.order_by(func.lower(O.name), O.id).limit(limit + 1)))
    page, more = rows[:limit], len(rows) > limit
    next_cursor = (encode_cursor(kind='rollout-organisations', search=search.casefold(),
                                 key=(page[-1].name.casefold(), page[-1].id), settings=settings)
                   if more and settings else None)
    return [{'id': row.id, 'name': row.name} for row in page], next_cursor


def rollouts(db, actor, settings=None, *, search=None, cursor=None, limit=None):
    _require_manager(actor)
    everyone = organisations(db)
    rows = db.scalars(select(m.FeatureRollout).order_by(m.FeatureRollout.name, m.FeatureRollout.id))
    selected, next_cursor = _organisation_selector(db, search=search, cursor=cursor, limit=limit, settings=settings)
    return {"rollouts": [_rollout(row, everyone) for row in rows], "organisations": selected,
            "organisations_next_cursor": next_cursor}


def _audited(values):
    # A count, not ids: the audit log is read by auditors, who may not see which organisations exist.
    return {"name": values["name"], "description": values["description"] or None, "stage": values["stage"], "percent": values["percent"],
            "organisations": len(values["organisation_ids"])}


def save_rollout(db, actor, flag_key, value, correlation_id):
    _require_manager(actor)
    everyone = organisations(db)
    chosen = sorted(set(value.organisation_ids))
    require(set(chosen) <= {o["id"] for o in everyone}, "ORGANISATION_NOT_FOUND", "Choose organisations from the list", 404)
    row, previous = _save(db, actor, m.FeatureRollout, "flag_key", flag_key, value, {
        "name": value.name, "description": value.description, "stage": value.stage, "percent": value.percent,
        "organisation_ids": chosen})
    after = _audited({**value.model_dump(), "organisation_ids": chosen})
    before = _audited(previous) if previous else dict.fromkeys(after)
    named = set(previous["organisation_ids"]) if previous else set()
    added, removed = len(set(chosen) - named), len(named - set(chosen))
    record_event(db, actor, "feature_rollout.update", target_id=row.id, target_label=row.name, correlation_id=correlation_id,
                 reason=f"{row.name}: {value.stage}" + (f"; organisations named: {added} added, {removed} removed" if added or removed else ""), changes={name: (before[name], after[name]) for name in after},
                 detail={"flag_key": flag_key, "organisations_added": added, "organisations_removed": removed})
    return _rollout(row, everyone)


def remove_rollout(db, actor, flag_key, rollout_id, expected_revision, correlation_id):
    """Undo of a new rollout: the feature follows each organisation's own flag again."""
    _require_manager(actor)
    # By id too: a rollout someone added again under this key is not the one being taken back.
    row = db.scalar(select(m.FeatureRollout).where(
        m.FeatureRollout.flag_key == flag_key, m.FeatureRollout.id == rollout_id).with_for_update())
    require(row is not None, "NOT_FOUND", "This record no longer exists", 404)
    expected(row, expected_revision)
    removed = _rollout(row, organisations(db))
    record_event(db, actor, "feature_rollout.delete", target_id=row.id, target_label=row.name, correlation_id=correlation_id,
                 reason=f"{row.name}: rollout removed", changes={name: (held, None) for name, held in _audited(removed).items()},
                 detail={"flag_key": flag_key})
    db.delete(row)
    return removed
