"""Stored rules with a date relative to the duty: found for the Rules pages, a rota and the host. Reads only. The pages get
the rules without a number (rule_numbers.py) and the damaged ones (rule_damage.py) in the same list."""
from sqlalchemy import Text, cast, or_, select

from apps.api import models as m
from packages.contracts.schemas import DUTY_RELATIVE_TOKENS
from packages.domain import rule_damage
from packages.domain.duty_relative_dates import notices, within

from . import rule_numbers

_POLICY = ('id', 'department_id', 'name', 'kind', 'status', 'active', 'starts_on', 'ends_on', 'definition')
_FACT = ('id', 'department_id', 'kind', 'person_id', 'status', 'on', 'starts_on', 'ends_on', 'data', 'request_id')


def _mentions(column):
    # The database finds the few candidates by text; the condition tree itself then decides.
    return or_(*(cast(column, Text).like(f'%"{token}"%') for token in sorted(DUTY_RELATIVE_TOKENS)))


def stored(connection, department_ids=None, *, statuses=('active', 'proposed'), fact_columns=_FACT):
    """Each such rule with its notices, for these departments. Named columns only, so the host can read an older schema
    (`fact_columns`: the ones it has)."""
    found = []
    for cls, names, body in ((m.Policy, _POLICY, m.Policy.definition), (m.SchedulingFact, [name for name in _FACT if name in fact_columns], m.SchedulingFact.data)):
        query = select(*(getattr(cls, name) for name in names)).where(_mentions(body), cls.status.in_(statuses)).order_by(cls.id)
        if department_ids is not None:
            query = query.where(cls.department_id.in_(department_ids))
        for row in connection.execute(query).mappings():
            found.extend({**notice, 'department_id': row['department_id']} for notice in notices(dict(row)))
    return found


def department_rows(db, department_id, statuses, *, facts=True):
    """Every rule and personal limit of a department in these states, as stored: (rules, personal limits). The one read for
    everything that is said about them."""
    def rows(cls, names):
        return [dict(row) for row in db.execute(select(*(getattr(cls, name) for name in names)).where(
            cls.department_id == department_id, cls.status.in_(statuses)).order_by(cls.id)).mappings()]
    return rows(m.Policy, (*_POLICY, 'revision')), rows(m.SchedulingFact, (*_FACT, 'revision', 'calendar_entry_id')) if facts else []


def _said(db, department_id, statuses):
    """What is said about them: (dates relative to the duty and damaged rules, limits without a number)."""
    from .scoring_defaults import seeded_rows
    policies, facts = department_rows(db, department_id, statuses)
    return ([notice for row in [*policies, *facts] for notice in [*notices(row), *rule_damage.notices(row)]],
            rule_numbers.described(policies, facts, lambda rows: seeded_rows(db, rows)))


def department_notices(db, department_id, day, *, waiting=True, ended=False):
    """In force or waiting, for the Rules pages; a line whose dates have passed is left out (not on its own rule's page, which
    an older rota opens: `ended`), and so is a rule of one rota. With the rules that have no number (rule_numbers.py)."""
    dated, numberless = _said(db, department_id, ('active', 'proposed') if waiting else ('active',))
    return [notice for notice in [*(notice for notice in dated if ended or within(notice, day)),
                                  *rule_numbers.true_on(numberless, day, ended=ended)] if notice['workspace_id'] is None]


def rota_notices(db, department_id, workspaces):
    """{rota id: the rules in force that can apply on its days}: one read for any number of rotas. The rules as they are
    now, so a corrected or retired one is gone at once, before the rota is checked again."""
    dated, numberless = _said(db, department_id, ('active',))
    return {workspace.id: [notice for notice in [
        *(notice for notice in dated if within(notice, workspace.starts_on, workspace.ends_on)),
        *rule_numbers.true_on(numberless, workspace.starts_on, workspace.ends_on)]
        if notice['workspace_id'] in (None, workspace.id)] for workspace in workspaces}
