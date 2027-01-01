"""Exercise the published-scope key through the real stamp and snapshot replay, without a database."""
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from apps.api import models as m, snapshots
from apps.api.errors import Problem
from apps.api.services import planning, planning_preparation, published_changes


@pytest.mark.parametrize('kind, reads_per_pass', [('publication.change', 1), ('publication.change.undo', 2)])
def test_published_scope_uses_only_this_pass_revision(monkeypatch, kind, reads_per_pass):
    plan = {'kind': kind, 'seed': 'edit', 'at': datetime(2026, 10, 1, tzinfo=UTC), 'checks': []}
    workspace = m.Workspace(id='draft', department_id='dept', base_publication_id='pub', status='draft',
                            revision=4, content_revision=3)
    rows = {m.Department: m.Department(id='dept', organisation_id='org'),
            m.Organisation: m.Organisation(id='org'), m.Publication: m.Publication(id='pub')}
    reads, gathers, scopes, checks = [], [], [], []

    def gather(*args, **kwargs):
        gathers.append(True)
        return {'department': {}, 'focus_ids': ['a', 'b'], 'fingerprint': 'fresh'}

    def scope(db, workspace, data):
        scopes.append(True)
        data['focus_ids'] = ['a']
        return True

    class ReachedCheck(Exception):
        pass

    def check(db, kind, data, *args, **kwargs):
        checks.append(data['focus_ids'])
        raise ReachedCheck

    monkeypatch.setattr(snapshots, 'currency_hint', lambda *_: {})
    monkeypatch.setattr(planning, 'validation_stamp', lambda *_: (4, 3, 'draft', None))
    monkeypatch.setattr(snapshots, '_gather_snapshot', gather)
    monkeypatch.setattr(published_changes, 'validation_scope', scope)
    monkeypatch.setattr(planning, 'command_compute', check)

    def attempt(replay, revision, **options):
        def scalar(query):
            assert list(query.selected_columns) == [m.PublicationChangeList.__table__.c.revision]
            assert list(query.compile().params.values()) == ['pub']
            reads.append((replay, revision))
            return revision

        with Session() as db:
            monkeypatch.setattr(db, 'connection', lambda: SimpleNamespace(info={}))
            monkeypatch.setattr(db, 'get', lambda model, ident: rows[model])
            monkeypatch.setattr(db, 'execute', lambda *_: [])
            monkeypatch.setattr(db, 'scalar', scalar)
            planning_preparation.bind(db, plan, replay=replay)
            with pytest.raises(ReachedCheck):
                planning.revalidate(db, workspace, final_compute=True, **options)

    attempt(False, 7)
    planning_preparation.restore_replay(plan)
    attempt(True, 7)
    attempt(True, 7)  # a second writer attempt consumes the serialized graph
    assert reads == [(False, 7)] * reads_per_pass + [(True, 7)] * (2 * reads_per_pass)
    assert gathers == scopes == [True]
    assert checks == [['a'], ['a'], ['a']]
    reads.clear()
    with pytest.raises(Problem) as stale:
        attempt(True, 8)
    assert (stale.value.status, stale.value.code) == (409, 'STALE_INPUTS')
    assert reads == [(True, 8)]
    assert len(checks) == 3

    # Without a stamp, read and compare the scope key even on replay.
    reads.clear()
    attempt(True, 7, edit_sources={})
    assert len(scopes) == 1
    attempt(True, 8, acquired_data=gather())
    assert reads == [(True, 7), (True, 8)]
    assert len(scopes) == 2
