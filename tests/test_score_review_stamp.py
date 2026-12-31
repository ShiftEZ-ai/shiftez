"""The currency stamp of a score review is worked out where the stored check is."""
from sqlalchemy import update

from apps.api import models as m
from apps.api.db import transaction


def test_a_warm_score_review_digests_the_stored_check_in_the_database(h, monkeypatch):
    from apps.api.services import score_review
    w = h.shift(h.workspace())['workspace']
    path = f"/api/workspaces/{w['id']}/score-review"
    built, lines = [], score_review.score_review_lines
    monkeypatch.setattr(score_review, 'score_review_lines', lambda *args: built.append(1) or lines(*args))
    first = h.get('coordinator', path)
    assert built == [1]
    digested, digest = [], score_review.digest
    monkeypatch.setattr(score_review, 'digest', lambda value: digested.append(value) or digest(value))
    assert h.get('coordinator', path) == first
    assert built == [1]
    assert digested and not any(isinstance(part, dict) and 'findings' in part for value in digested for part in value)
    # A stored check that changes by itself, with every revision as it was, is read again.
    with transaction(h.app.state.engine, write=True) as db:
        check = {**db.get(m.Workspace, w['id']).validation, 'evaluated_at': '2026-01-01T00:00:00+00:00'}
        db.execute(update(m.Workspace.__table__).where(m.Workspace.__table__.c.id == w['id']).values(validation=check))
    h.get('coordinator', path)
    assert built == [1, 1]
