"""Resolve a department's catalogue version with verified maintenance provenance."""
from sqlalchemy import select
from types import SimpleNamespace
from typing import NamedTuple

from apps.api import models as m
from apps.api.auth import can_read_rules
from apps.api.serialization import record
from packages.domain.rule_lines import SCORING_DEFAULT_SOURCE, older_rules
from scripts.system_command import MAINTENANCE_ISSUER, MAINTENANCE_SUBJECT


class CatalogueState(NamedTuple):
    version: int
    native: set  # entry IDs of the native rules that already preclude a department conversion
    older: list  # the rules in the older form that make the version 1


def department_version(db, department_id, policies=None):
    return catalogue_state(db, department_id, policies).version


def is_scoring_default(db, department_id, policy):
    """Whether one approved older-kind rule is a seeded default or its reviewed successor, whatever its dates or state."""
    default_actor_id = _default_actor_id(db)
    policy = {**record(policy), 'status': 'active'}
    return not older_rules([policy], default_actor_id=default_actor_id,
                           lineage=_lineage(db, department_id, [policy], default_actor_id))


def older_form_refusal(actor, older, *, native=(), waiting=False):
    """Why a version 2 rule must wait for the older rules, and the next step. Only rule readers are told a name.
    `waiting`: the rule is already proposed, and a waiting proposal itself blocks the conversion."""
    # A native rule or a one-rota rule blocks the department conversion (plan_v2), so moving is no way out then.
    movable = not native and not any(p['definition'].get('workspace_id') for p in older)
    more, named = len(older) - 1, can_read_rules(actor)
    subject = (f'"{min(p["name"] for p in older)}"' + (f' and {more} more rule{"s" if more > 1 else ""}' if more else '')
               if named else 'A rule of this department')
    verb, them = ('are', 'them') if named and more else ('is', 'it')
    if waiting:
        step = f'Retire {them}, then approve this rule.' + (
            f' Or decline this rule, move {them} into the catalogue and propose it again.' if movable else '')
    else:
        step = f'{f"Move {them} into the catalogue or retire" if movable else "Retire"} {them}, then propose this rule again.'
    return f'{subject} {verb} stored in the older form. {step}'


def _default_actor_id(db):
    return db.scalar(select(m.Identity.id).where(m.Identity.issuer == MAINTENANCE_ISSUER,
        m.Identity.subject == MAINTENANCE_SUBJECT, m.Identity.disabled.is_(True)))


def catalogue_state(db, department_id, policies=None, *, day=None):
    """The department's catalogue version on `day` (its own today by default), and the rules that decide it."""
    from packages.domain.rule_catalogue_migration import native_default
    from .independence import today

    default_actor_id = _default_actor_id(db)
    if policies is None:
        policies = dict.fromkeys([*db.scalars(select(m.Policy).where(
            m.Policy.department_id == department_id, m.Policy.status == 'active')),
            *(p for p in set(db.new) | set(db.dirty) if isinstance(p, m.Policy))])
        policies = [p for p in policies if p not in db.deleted
                    and p.department_id == department_id and p.status == 'active']
    policies = [p if isinstance(p, dict) else record(p) for p in policies]
    native = {rule['id'] for p in policies if p['status'] == 'active' and p['kind'] == 'catalogue'
              and (rule := p['definition']['rule']).get('catalogue_version') == 2
              and rule['id'] != 'team_leads' and not native_default(p, default_actor_id)}
    older = older_rules(policies, default_actor_id=default_actor_id, day=day or today(db, department_id),
                        lineage=_lineage(db, department_id, policies, default_actor_id))
    return CatalogueState(1 if older else 2, native, older)


def _lineage(db, department_id, policies, default_actor_id):
    """The stored versions a seeded default's reviewed successors replaced."""
    lineage, seen = [], {p['id'] for p in policies}
    pending = [p for p in policies if p['status'] == 'active']
    while pending:
        policy = pending.pop()
        definition = policy['definition']
        previous_id = definition.get('replaces_id')
        if (policy['kind'] not in {'balance_goal', 'block_quota'} or not policy.get('approved_by')
                or definition.get('severity') != 'advisory' or definition.get('merged_ids')
                or not previous_id or previous_id in seen
                or (policy.get('source') == SCORING_DEFAULT_SOURCE and default_actor_id
                    and policy.get('created_by') == default_actor_id == policy.get('approved_by'))):
            continue
        seen.add(previous_id)
        from .common import history_version
        version = history_version(db, SimpleNamespace(department_id=department_id), 'policy', previous_id)
        previous = version.snapshot if version is not None else None
        if previous:
            lineage.append(previous)
            if previous['kind'] == policy['kind']:
                pending.append(previous)
    return lineage
