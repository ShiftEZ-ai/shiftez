"""Small facts read from inside a publication, kept per process so that later reads need not open it again.

A publication's snapshot and check never change (the database refuses it), so a kept fact never expires; only the number
of entries is bounded. Nothing here decides who may see a publication: callers pass publications their reader may see."""
from collections import OrderedDict
from threading import Lock
from weakref import ref

_LIMIT = 4096
_publication_facts: OrderedDict = OrderedDict()
_LOCK = Lock()


def _held(db, publications, fact):
    engine = ref(db.get_bind().engine)
    keys = {p.id: (engine, p.department_id, p.id, fact) for p in publications}
    found = {}
    with _LOCK:
        for pid, key in keys.items():
            if key in _publication_facts:
                _publication_facts.move_to_end(key)
                found[pid] = _publication_facts[key]
    return keys, found


def _keep(keys, values):
    with _LOCK:
        for key in [key for key in _publication_facts if key[0]() is None]:
            del _publication_facts[key]
        for pid, value in values.items():
            _publication_facts[keys[pid]] = value
        while len(_publication_facts) > _LIMIT:
            _publication_facts.popitem(last=False)


def _one(db, publication, fact, read):
    keys, found = _held(db, [publication], fact)
    if publication.id not in found:
        found[publication.id] = read()
        _keep(keys, found)
    return found[publication.id]


def issued_counts(db, publication):
    """The counts of the check it was issued with."""
    from packages.domain.rota_summary import rota_summary
    return dict(_one(db, publication, 'issued_counts', lambda: rota_summary(publication.validation)['issued_counts']))


def issued_valid(db, publication):
    return _one(db, publication, 'issued_valid', lambda: publication.validation["valid"])
