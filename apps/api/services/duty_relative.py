"""Stored rules with a date relative to the duty: found for the Rules pages, a rota and the host. Reads only."""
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


def stored(connection, department_ids=None, *, statuses=('active', 'proposed')):
    """Each such rule with its notices, for these departments. Named columns only, so the host can read an older schema."""
    found = []
    for cls, names, body in ((m.Policy, _POLICY, m.Policy.definition), (m.SchedulingFact, _FACT, m.SchedulingFact.data)):
        query = select(*(getattr(cls, name) for name in names)).where(_mentions(body), cls.status.in_(statuses)).order_by(cls.id)
        if department_ids is not None:
            query = query.where(cls.department_id.in_(department_ids))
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


def rota_notices(db, department_id, workspaces):
    """{rota id: the rules in force that can apply on its days}: one read for any number of rotas. The rules as they are
    now, so a corrected or retired one is gone at once, before the rota is checked again."""
    found = stored(db, [department_id], statuses=('active',))
    return {workspace.id: [_public(notice) for notice in found if within(notice, workspace.starts_on, workspace.ends_on)
                           and notice['workspace_id'] in (None, workspace.id)] for workspace in workspaces}
