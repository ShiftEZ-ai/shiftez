"""Resolve a department's catalogue version with verified maintenance provenance."""
from sqlalchemy import select
from types import SimpleNamespace
from typing import NamedTuple

from apps.api import models as m
from apps.api.auth import can_read_rules
from packages.domain.rule_lines import SCORING_DEFAULT_SOURCE, older_rules
from scripts.system_command import MAINTENANCE_ISSUER, MAINTENANCE_SUBJECT


VERSION_FIELDS = ('id', 'department_id', 'name', 'kind', 'status', 'definition', 'source', 'created_by', 'approved_by')


class CatalogueState(NamedTuple):
    version: int
    native: set  # entry IDs of the native rules that already preclude a department conversion
    older: list  # the rules in the older form that make the version 1


def department_version(db, department_id, policies=None):
    return catalogue_state(db, department_id, policies).version


def older_form_refusal(db, actor, rules, *, allow_move=True):
    """Why a new version 2 rule must wait for these older rules, and the next step. Only rule readers are told a name.
    The reviewed department conversion is offered only where its own preview takes every one of the rules along."""
    from .rule_catalogue_v2 import plan
    preview = plan(db, actor)
    movable = allow_move and not preview['blocked'] and {p['id'] for p in rules} <= {row['source_policy_id'] for row in preview['bindings']}
    more, named = len(rules) - 1, can_read_rules(actor)
    subject = (f'"{min(p["name"] for p in rules)}"' + (f' and {more} more rule{"s" if more > 1 else ""}' if more else '')
               if named else 'A rule of this department')
    verb, them = ('are', 'them') if named and more else ('is', 'it')
    step = f'Move {them} into the catalogue or retire {them}' if movable else f'Retire {them}'
    return f'{subject} {verb} stored in the older form. {step}, then propose this rule again.'


def catalogue_state(db, department_id, policies=None):
    """The department's catalogue version, and the rules that decide it."""
    from packages.domain.rule_catalogue_migration import native_default

    default_actor_id = db.scalar(select(m.Identity.id).where(m.Identity.issuer == MAINTENANCE_ISSUER,
        m.Identity.subject == MAINTENANCE_SUBJECT, m.Identity.disabled.is_(True)))
    if policies is None:
        policies = dict.fromkeys([*db.scalars(select(m.Policy).where(
            m.Policy.department_id == department_id, m.Policy.status == 'active')),
            *(p for p in set(db.new) | set(db.dirty) if isinstance(p, m.Policy))])
        policies = [p for p in policies if p not in db.deleted
                    and p.department_id == department_id and p.status == 'active']
    # The rules are read here and never changed, so their stored definitions need no copy.
    policies = [p if isinstance(p, dict) else {field: getattr(p, field) for field in VERSION_FIELDS} for p in policies]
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
    native = {rule['id'] for p in policies if p['status'] == 'active' and p['kind'] == 'catalogue'
              and (rule := p['definition']['rule']).get('catalogue_version') == 2
              and rule['id'] != 'team_leads' and not native_default(p, default_actor_id)}
    older = older_rules(policies, default_actor_id=default_actor_id, lineage=lineage)
    return CatalogueState(1 if older else 2, native, older)
