"""Presence of a row explicitly classifies a sign-in or person as test data."""
from sqlalchemy import delete, event, insert, select

from apps.api import models as m
from apps.api.db import OrganisationContextError
from .common import chunked_ids


def _forget(session, *_):
    for key in ('identity_test_flags', 'person_test_flags'):
        session.info.pop(key, None)


def _forget_at_end(session, transaction):
    if transaction.parent is None:
        _forget(session)


def _track(db):
    if not db.info.get('test_classification_events'):  # survives bulk preview metadata restores (bulk.py)
        event.listen(db, 'after_soft_rollback', _forget)
        event.listen(db, 'after_transaction_end', _forget_at_end)
        db.info['test_classification_events'] = True


def _require_scope(db, organisation_id, row=None):
    """Require an active transaction organisation context matching both caller and row."""
    if (not organisation_id or db is None or db.info.get('rota_organisation_id') != organisation_id
            or row is not None and row.organisation_id != organisation_id):
        raise OrganisationContextError("Classification requires the current organisation")


def _known(db, model, organisation_id):
    _track(db)
    if model is m.Person:
        _require_scope(db, organisation_id)
        return db.info.setdefault('person_test_flags', {}).setdefault(organisation_id, {})
    return db.info.setdefault('identity_test_flags', {})


def is_test_identity(value, db=None, *, organisation_id=None):
    """Use the same scoped EXISTS predicate for SQL filters and individual Python reads."""
    if value is None:
        return False
    model = value if isinstance(value, type) else type(value)
    if model is m.Person:
        _require_scope(db, organisation_id, None if value is model else value)
        T = m.PersonTestClassification
        marked = select(T.person_id).where(T.person_id == m.Person.id, T.organisation_id == organisation_id,
                                           T.organisation_id == m.Person.organisation_id).correlate_except(T).exists()
    elif model is m.Identity:
        T = m.TestClassification
        marked = select(T.identity_id).where(T.identity_id == model.id).correlate_except(T).exists()
    else:
        raise TypeError("Only identities and people can be classified")
    if isinstance(value, type):
        return marked
    known = _known(db, model, organisation_id)
    if value.id not in known:
        known[value.id] = db.scalar(select(marked).select_from(model).where(model.id == value.id)) is True
    return known[value.id]


def classified_ids(db, model, ids, *, organisation_id=None):
    marked = is_test_identity(model, db, organisation_id=organisation_id)
    found = set()
    for batch in chunked_ids(ids, db=db):
        found.update(db.scalars(select(model.id).where(model.id.in_(batch), marked)))
    return found


def preload(db, model, ids, *, organisation_id):
    """Read many records' flags in one query, so per-record checks in a batch reuse them."""
    known = _known(db, model, organisation_id)
    missing = set(ids) - known.keys()
    marked = classified_ids(db, model, missing, organisation_id=organisation_id)
    known.update({record_id: record_id in marked for record_id in missing})


def write_classification(db, row, enabled, *, previous=None, organisation_id=None):
    """Change a scoped record's flag and return the prior state for auditing.

    A caller that has just created `row` passes previous=False instead of reading it back."""
    person = isinstance(row, m.Person)
    if person:
        _require_scope(db, organisation_id, row)
    elif not isinstance(row, m.Identity):
        raise TypeError("Only identities and people can be classified")
    if previous is None:
        previous = is_test_identity(row, db, organisation_id=organisation_id)
    if previous != enabled:
        if not person:
            db.info.setdefault('_rights_changed', set()).add(row.id)  # it decides what they may read (announce_rights)
        if person:
            if enabled:
                db.execute(insert(m.PersonTestClassification).values(organisation_id=organisation_id, person_id=row.id))
            else:
                db.execute(delete(m.PersonTestClassification).where(
                    m.PersonTestClassification.organisation_id == organisation_id,
                    m.PersonTestClassification.person_id == row.id))
        elif enabled:
            db.execute(insert(m.TestClassification).values(identity_id=row.id))
        else:
            db.execute(delete(m.TestClassification).where(m.TestClassification.identity_id == row.id))
    _known(db, type(row), organisation_id)[row.id] = enabled
    return previous
