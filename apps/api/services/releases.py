"""Release notes for every organisation, and how far each optional feature is rolled out.

Both are platform data. Anyone signed in reads the published notes of the versions that run here; only the Developer
role writes notes or moves a rollout. feature_flags.py decides what a rollout means for one organisation.
"""
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import record
from apps.api.version import __version__
from packages.contracts import schemas as s
from .common import expected
from .feature_flags import reaches


def _order(version):
    return tuple(map(int, version.split(".")))


def _can_manage(actor):
    return actor.agent_grant_id is None and actor.permits(*s.PERMISSIONS["releases.manage"])


def _require_manager(actor):
    require(actor.agent_grant_id is None, "FORBIDDEN", "Your current role does not permit this action", 403)
    require_role(actor, *s.PERMISSIONS["releases.manage"])


def _note(row):
    return {**record(row, exclude=("created_at", "updated_by")), "upcoming": _order(row.version) > _order(__version__)}


def listing(db, actor):
    """Newest version first. Notes written ahead of an update stay with their writers until that version runs here."""
    manager = _can_manage(actor)
    query = select(m.ReleaseNote)
    if not manager:
        query = query.where(m.ReleaseNote.published_at.is_not(None))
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
        "published_at": (stored or m.now()) if value.published else None})
    was = bool(previous and previous["published_at"])
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action="release_note.update",
                        target_id=row.id, reason=f"{'Published' if value.published else 'Saved a draft of'} {version}",
                        detail={"target_label": version, "previous_published": was, "published": value.published,
                                "previous_title": previous and previous["title"], "title": row.title,
                                "items": len(row.items)},
                        correlation_id=correlation_id))
    return _note(row)


def organisations(db):
    """Every organisation by id and name, for the Developer role's rollout choices only."""
    return [{"id": ident, "name": name} for ident, name in db.execute(
        select(m.Organisation.id, m.Organisation.name).order_by(m.Organisation.name, m.Organisation.id))]


def _rollout(row, everyone):
    return {**record(row, exclude=("created_at", "updated_by")), "reached": sum(reaches(row, o["id"]) for o in everyone)}


def rollouts(db, actor):
    _require_manager(actor)
    everyone = organisations(db)
    rows = db.scalars(select(m.FeatureRollout).order_by(m.FeatureRollout.name, m.FeatureRollout.id))
    return {"rollouts": [_rollout(row, everyone) for row in rows], "organisations": everyone}


def _audit_rollout(db, actor, row, action, reason, detail, correlation_id):
    # Counts, not ids: the log is read by auditors, who may not see which organisations exist.
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action=action, target_id=row.id,
                        reason=reason, detail={"target_label": row.name, "flag_key": row.flag_key, **detail},
                        correlation_id=correlation_id))


def _reach(values):
    return {"stage": values["stage"], "percent": values["percent"], "organisations": len(values["organisation_ids"])}


def save_rollout(db, actor, flag_key, value, correlation_id):
    _require_manager(actor)
    everyone = organisations(db)
    chosen = sorted(set(value.organisation_ids))
    require(set(chosen) <= {o["id"] for o in everyone}, "ORGANISATION_NOT_FOUND", "Choose organisations from the list", 404)
    row, previous = _save(db, actor, m.FeatureRollout, "flag_key", flag_key, value, {
        "name": value.name, "description": value.description, "stage": value.stage, "percent": value.percent,
        "organisation_ids": chosen})
    detail = _reach({**value.model_dump(), "organisation_ids": chosen})
    before = _reach(previous) if previous else dict.fromkeys(detail)
    _audit_rollout(db, actor, row, "feature_rollout.update", f"{row.name}: {value.stage}",
                   {**detail, **{f"previous_{name}": held for name, held in before.items()}}, correlation_id)
    return _rollout(row, everyone)


def remove_rollout(db, actor, flag_key, expected_revision, correlation_id):
    """Undo of a new rollout: the feature follows each organisation's own flag again."""
    _require_manager(actor)
    row = db.scalar(select(m.FeatureRollout).where(m.FeatureRollout.flag_key == flag_key).with_for_update())
    require(row is not None, "NOT_FOUND", "This record no longer exists", 404)
    expected(row, expected_revision)
    removed = _rollout(row, organisations(db))
    _audit_rollout(db, actor, row, "feature_rollout.delete", f"{row.name}: rollout removed",
                   {f"previous_{name}": held for name, held in _reach(removed).items()}, correlation_id)
    db.delete(row)
    return removed
