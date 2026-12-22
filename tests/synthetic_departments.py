"""Seed any size and shape of synthetic department into a test harness, through the public API.

    from tests.synthetic_departments import seed_synthetic
    department = seed_synthetic(h, 's', 'multi-site', seed=7)
    department.ids['p000'], department.receipt['workspace'], department.sessions()

The product's request limits stay on. When the seeder is told to wait, the limiter's clock moves instead of the test
sleeping, and `waits` keeps every pause.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from apps.api import models as m, rate_limit
from apps.api.db import transaction
from packages.domain.patterns import day_of
from scripts.golden_department import api_transport, load_department, seed_department
from scripts.synthetic_shapes import SHAPES


def sessions_by_occurrence(data, ids, spec):
    """The rota's sessions by (series key, local start day)."""
    series = {ids[key]: key for key in spec['series']}
    zone = data['organisation']['timezone']
    return {(series[row['series_id']], day_of(row['start'], zone).isoformat()): row for row in data['shifts']
            if row['series_id'] in series}


@contextmanager
def limiter_clock(now=None):
    """Yield (sleep, waits, windows) for the product's own request limiter; its counting and limits are untouched.

    Its clock stands still except for sleeping, so a slow machine never turns the minute. `now` is for a test that turns
    it itself. `windows` has the end of the window the limiter counted each command in.
    """
    waits, windows, start, hit = [], [], m.now(), rate_limit.hit
    now = now or (lambda: start)
    clock = SimpleNamespace(RateLimit=m.RateLimit, Session=m.Session, now=lambda: now() + timedelta(seconds=sum(waits)))

    def counted(conn, scope, *rest):
        hits, ends = hit(conn, scope, *rest)
        if scope == 'commands':
            windows.append(ends)
        return hits, ends
    with patch.object(rate_limit, 'm', clock), patch.object(rate_limit, 'hit', counted):
        yield waits.append, waits, windows


@dataclass
class SyntheticDepartment:
    h: object
    spec: dict
    receipt: dict
    waits: list = field(default_factory=list)

    @property
    def ids(self):
        return self.receipt['ids']

    def snapshot(self):
        return self.h.snapshot(self.receipt['workspace'])

    def sessions(self, data=None):
        return sessions_by_occurrence(data or self.snapshot(), self.ids, self.spec)


def use_timezone(h, zone):
    """Give a fresh harness organisation the timezone a shape needs, as `init-demo --timezone` does."""
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = zone


def seed_synthetic(h, size='s', shape='clinic', seed=0):
    if zone := SHAPES.get(shape, {}).get('timezone'):
        use_timezone(h, zone)
    zone = h.get('coordinator', '/api/me')['organisation']['timezone']
    spec = load_department(size, zone, shape, seed)
    print(f'Synthetic department: size {size}, shape {shape}, seed {seed}, timezone {zone}')
    with limiter_clock() as (sleep, waits, _):
        receipt = seed_department(spec, *api_transport(h.client, sleep))
    return SyntheticDepartment(h, spec, receipt, waits)
