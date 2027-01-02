"""Facts behind a kept answer never change in place (Refs #4475).

`conditions.bound_fact_cache` knows its facts by identity and size, which keeps it fast but blind to an edit inside a
fact of the same size: the old answer would be given again. `facts_stay_fixed()` makes such an edit fail. It copies the
facts when an answer is first kept, compares them each time kept answers are read and once more when the block ends.
Replacing a fact (`{**data, 'people': ...}`) stays allowed, as that already starts new answers.

It lives only here: the product has no switch, no wrapper and no extra work for it. It compares all facts on every read,
so use it with small departments, and not around a test that edits its own facts in place on purpose.
"""
from contextlib import contextmanager
import copy
import gc

import pytest

from packages.domain import conditions, finding_causes, score, validation

CACHE_READERS = conditions, validation, score
SNAPSHOT_USERS = conditions, validation, finding_causes


@contextmanager
def snapshots_released():
    """Check every snapshot created in the block, even if another caller owns one on this worker."""
    # Keep the original objects alive so a new snapshot cannot reuse an exempt ID.
    snapshot = conditions.EvaluationSnapshot
    existing = {id(obj): obj for obj in gc.get_objects() if type(obj) is snapshot}
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
        leaked = sum(1 for obj in gc.get_objects() if type(obj) is snapshot and id(obj) not in existing)
        assert not leaked, f'{leaked} new evaluation snapshot(s) retained'
    finally:
        if enabled:
            gc.enable()


class Facts:
    """The facts of one snapshot: the objects themselves, and what they held at first."""

    def __init__(self, data):
        self.now = {key: data.get(key) for key in conditions._SNAPSHOT_FACT_KEYS}
        self.before = copy.deepcopy(self.now)

    def check(self):
        if self.now != self.before:
            edited = ', '.join(key for key, value in self.now.items() if value != self.before[key])
            raise AssertionError(f'Edited in place while answers about them were kept: {edited}. '
                                 'Give the edited facts a new list or dict instead.')


@contextmanager
def facts_stay_fixed():
    """Fail on an in-place edit of any fact that kept answers rely on. Yields the facts under guard so far."""
    guarded, caches = [], {}
    read_cache, plain_snapshot = conditions.bound_fact_cache, conditions.EvaluationSnapshot

    def guard(data):
        guarded.append(Facts(data))
        return guarded[-1]

    class GuardedSnapshot(plain_snapshot):
        __slots__ = ('facts',)

        def __init__(self, facts):
            self.facts = guard(facts)
            super().__init__(facts)

    def checked(slot):
        def read(snapshot):
            snapshot.facts.check()
            return slot.__get__(snapshot)
        return property(read, slot.__set__)

    for name in plain_snapshot.__slots__:
        if name != 'fact_token':  # Read only by bound_fact_cache, which is checked below.
            setattr(GuardedSnapshot, name, checked(getattr(plain_snapshot, name)))

    def checked_cache(cache, data):
        fresh = not cache
        kept = read_cache(cache, data)
        if kept is not None:
            if fresh or id(kept) not in caches:  # Holds the cache, so its id cannot be reused meanwhile.
                caches[id(kept)] = kept, data.facts if type(data) is GuardedSnapshot else guard(data)
            caches[id(kept)][1].check()
        return kept

    with pytest.MonkeyPatch.context() as patch:
        for module in CACHE_READERS:
            patch.setattr(module, 'bound_fact_cache', checked_cache)
        for module in SNAPSHOT_USERS:
            patch.setattr(module, 'EvaluationSnapshot', GuardedSnapshot)
        yield guarded
    for facts in guarded:
        facts.check()
