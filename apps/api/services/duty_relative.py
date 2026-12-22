"""Stored rules with a date relative to the duty: found for the Rules pages, a rota and the host. Reads only."""
import json

from sqlalchemy import Text, cast, or_, select

from apps.api import models as m
from packages.contracts.schemas import DUTY_RELATIVE_TOKENS
from packages.domain.duty_relative_dates import notices, within
from packages.domain.rule_lines import fact_policy

_POLICY = ('id', 'department_id', 'name', 'kind', 'status', 'starts_on', 'ends_on', 'definition')
_FACT = ('id', 'department_id', 'kind', 'person_id', 'status', 'on', 'starts_on', 'ends_on', 'data')


def _mentions(column):
    # The database finds the few candidates by text; the condition tree itself then decides.
    return or_(*(cast(column, Text).like(f'%"{token}"%') for token in sorted(DUTY_RELATIVE_TOKENS)))


def stored(connection, department_ids=None, *, ids=None, statuses=('active', 'proposed')):
    """Each such rule with its notices, for these departments. Named columns only, so the host can read an older schema."""
    found = []
    for cls, names, body in ((m.Policy, _POLICY, m.Policy.definition), (m.SchedulingFact, _FACT, m.SchedulingFact.data)):
        query = select(*(getattr(cls, name) for name in names)).where(_mentions(body)).order_by(cls.id)
        if department_ids is not None:
            query = query.where(cls.department_id.in_(department_ids))
        query = query.where(cls.id.in_(ids)) if ids is not None else query.where(cls.status.in_(statuses))
        for row in connection.execute(query).mappings():
            policy = dict(row) if cls is m.Policy else {**fact_policy(dict(row)), 'status': row['status']}
            found.extend({**notice, 'department_id': row['department_id'], 'workspace_id': policy['definition'].get('workspace_id')}
                         for notice in notices(policy))
    return found


def _public(notice):
    return {key: value for key, value in notice.items() if key not in ('department_id', 'workspace_id')}


def department_notices(db, department_id, day, *, waiting=True):
    """In force or waiting, for the Rules pages; a line whose dates have passed is left out."""
    return [_public(notice) for notice in stored(db, [department_id], statuses=('active', 'proposed') if waiting else ('active',))
            if within(notice, day)]


def rota_notices(db, workspace, check):
    """The ones this rota is checked against: the rules its check read, or, before any check, the rules in force."""
    sources = ((check or {}).get('fix_list_context') or {}).get('sources')
    checked = {json.loads(key)[0] for key in sources} if sources is not None else None
    return [_public(notice) for notice in stored(db, [workspace.department_id], ids=checked, statuses=('active',))
            if within(notice, workspace.starts_on, workspace.ends_on)
            and notice['workspace_id'] in (None, workspace.id)]
