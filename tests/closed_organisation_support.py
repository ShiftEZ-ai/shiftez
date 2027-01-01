"""Synthetic closed organisations for API and hosted browser checks. Never enable a closure writer."""
from apps.api import models as m
from apps.api.db import transaction

from .test_accounts import PASSWORD, sign_in
from .test_platform_organisations import REASON, accept, post, value
from .test_support_access import ask, decide

CLOSED_REASON = 'Synthetic private closure note'
PAUSE_REASON = 'Synthetic private pause note'
EMPTY_NAME = 'Closed without departments (test)'


def mark_closed(db, organisation_id, *, paused=False):
    row = db.get(m.Organisation, organisation_id)
    row.closed_at, row.closed_reason = m.now(), CLOSED_REASON
    row.paused_at, row.paused_reason = (row.closed_at if paused else None), PAUSE_REASON


def seed_closed_organisations(h):
    """Return (retained_id, empty_id). Configure h's managed users file before calling, as for browser support."""
    request = value()
    retained = request['id']
    accept(h, post(h, body=request)['one_time_link'])
    admin, status = sign_in(h, request['first_admin']['username'], PASSWORD)
    assert status == 200
    try:
        decide(admin, ask(h, retained))
    finally:
        admin.close()

    with transaction(h.app.state.engine, write=True) as db:
        second = m.Department(organisation_id=retained, name='Returns (test)')
        db.add(second)
        db.flush()
        department = second.id
    post(h, f'/{retained}/support', {'department_id': department, 'hours': 2, 'reason': REASON})
    with transaction(h.app.state.engine, write=True) as db:
        mark_closed(db, retained)
        empty = m.Organisation(name=EMPTY_NAME, closed_at=m.now(), closed_reason=CLOSED_REASON,
                               paused_at=m.now(), paused_reason=PAUSE_REASON)
        db.add(empty)
        db.flush()
        return retained, empty.id
