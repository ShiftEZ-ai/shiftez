"""A draft's captured settings stay its own when Python gives a dropped row's address to the next one (#4192).

latest_for_verified() remembers what it read for a row under the row's address, until the row is verified. A
transaction keeps few verified settings; for one that it had to let go, verify_in_transaction() takes what is remembered
without another integrity check. So an entry left by a dropped row must never answer for another row."""
from dataclasses import replace
from random import Random
import weakref

import pytest

from apps.api import models as m, workspace_baselines as baselines
from apps.api.db import transaction
from apps.api.settings import Settings

DATABASES = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


class Addresses:
    """id() for baseline rows as the allocator may give them: the address freed last goes to the next new row."""

    def __init__(self):
        self.given = []

    def __call__(self, value):
        if not isinstance(value, m.WorkspaceBaseline):
            return id(value)
        for row, address in self.given:
            if row() is value:
                return address
        free = [entry for entry in self.given if entry[0]() is None]
        if free:
            self.given.remove(free[-1])
        address = free[-1][1] if free else len(self.given) + 1
        self.given.append((weakref.ref(value), address))
        return address


@pytest.fixture
def captured(h, monkeypatch):
    """Four drafts with different captured settings, all known to this process, and room for one in a transaction."""
    drafts, organisation, engine = [], h.seed['organisation_id'], h.app.state.engine
    for number in range(4):
        h.configure('services', {'name': f'Synthetic clinic {number}', 'starts_on': '2020-01-01'})
        drafts.append(h.workspace(f'Synthetic draft {number}')['id'])
    options = engine.get_execution_options()
    small = replace(options.get('rota_write_settings') or Settings(), verified_baseline_cache_entries=1)
    monkeypatch.setattr(engine, 'get_execution_options', lambda: {**options, 'rota_write_settings': small})
    monkeypatch.setattr(baselines, 'id', Addresses(), raising=False)
    with transaction(engine) as db:
        own = {draft: baselines.verify_in_transaction(db, baselines.latest_for_verified(db, draft, organisation))
               for draft in drafts}
        assert len({baselines.snapshot_hash(payload) for payload in own.values()}) == len(drafts)
    return engine, organisation, drafts, own


@DATABASES
def test_an_evicted_baseline_is_not_answered_with_a_dropped_rows_settings(captured):
    engine, organisation, (first, second, third, _), own = captured
    with transaction(engine) as db:
        row = baselines.latest(db, first)
        assert baselines.verify_in_transaction(db, row) == own[first]
        baselines.verify_in_transaction(db, baselines.latest(db, second))  # the first one is let go
        assert list(db.info['_verified_baselines']) != [(row.id, row.payload_hash)]
        del row
        unread = baselines.latest_for_verified(db, third, organisation)
        address = baselines.id(unread)
        del unread

        row = baselines.latest(db, first)
        assert baselines.id(row) == address, 'the case needs the address of the dropped row'
        found = baselines.verify_in_transaction(db, row)
        assert found != own[third], "another draft's settings"
        assert found == own[first]


@DATABASES
def test_random_reads_in_one_transaction_give_each_draft_its_own_settings(captured):
    engine, organisation, drafts, own = captured
    pick, rows, read, wrong = Random(4192), {}, 0, []
    with transaction(engine) as db:
        for step in range(600):
            draft = pick.choice(drafts)
            action = pick.choice(('load', 'load to verify', 'verify', 'verify', 'drop', 'drop'))
            if action == 'load':
                rows[draft] = baselines.latest(db, draft)
            elif action == 'load to verify':
                rows[draft] = baselines.latest_for_verified(db, draft, organisation)
            elif action == 'drop':
                rows.pop(draft, None)
            elif draft in rows:
                read += 1
                if baselines.verify_in_transaction(db, rows[draft]) != own[draft]:
                    wrong.append(step)
    assert read > 50
    assert not wrong, f"{len(wrong)} of {read} reads gave another draft's settings, first at step {wrong[0]}"
