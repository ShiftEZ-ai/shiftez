"""A mandatory limit needs a number: the one refusal every way into force uses, and the stored rules without one."""
from sqlalchemy import select

from apps.api import models as m
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts.schemas import NO_NUMBER, NO_NUMBER_FIX, NO_NUMBER_RETURN
from packages.domain.duty_relative_dates import within
from packages.domain.rule_lines import fact_policy
from packages.domain.rule_numbers import (allows_exception, has_number, judgeable, lacks_number, lines_limit_nothing, missing_from, notice, over,
                                          rule_in_force, same_idea, source_ids, takes_limit_away)

from .independence import today
from .scoring_defaults import seeded_rows


def _refuse(refused, message=f'{NO_NUMBER} {NO_NUMBER_FIX}'):
    require(not refused, 'RULE_NUMBER_MISSING', message, 422)


def _takes_away(db, actor, rule, day, replaced):
    """Whether the rule takes a number that holds somebody away from the versions with these ids. One that keeps its own
    number, as almost every rule does, is told without a read. A combined rule takes over what a rota-only one held."""
    if not replaced or has_number(rule, day):
        return False
    from .rule_family import as_department_rules
    rows = [record(policy) for policy in db.scalars(select(m.Policy).where(
        m.Policy.department_id == actor.department_id, m.Policy.id.in_(replaced)))]
    return takes_limit_away(rule, day, as_department_rules(db, actor, seeded_rows(db, [row for row in rows if judgeable(row)])))


def require_number(db, actor, policy, replaced=()):
    """Refuse a rule that would come into force, or wait for approval, as a mandatory limit without a number. `replaced`:
    the ids of the versions it takes over from."""
    rule = policy.definition['rule']
    day = today(db, actor.department_id)
    if lines_limit_nothing(rule, day):
        _refuse(True)
    elif _takes_away(db, actor, rule, day, replaced):
        # A limit only for people who had left before it begins, with nothing placed since, takes nothing away.
        from .rule_effects import changed_periods
        _refuse(changed_periods(db, actor, [policy]))


def check_warnings(db, actor, rule, day, replaced, *, stored):
    """What the rule check says. The approver reads it of any version without a number, also of a new one without a line
    (`stored`); the editor when the change would be refused."""
    said = lacks_number(rule, day) if stored else lines_limit_nothing(rule, day) or _takes_away(db, actor, rule, day, replaced)
    return [{'kind': 'no_number', 'message': NO_NUMBER}] if said else []


def without_number(db, actor, policies, replaced=()):
    """The earlier versions that would come back in force as limits without a number. One that is over limits nobody."""
    policies = [policy for policy in policies if missing_from(policy.definition['rule']) is not None]
    if not policies:
        return []
    day = today(db, actor.department_id)
    return [policy for policy, row in zip(policies, seeded_rows(db, [record(policy) for policy in policies]), strict=True)
            if (rule := row['definition']['rule']) and not over(rule, day)
            and (lines_limit_nothing(rule, day) or _takes_away(db, actor, rule, day, replaced))]


def require_restore(db, actor, policy, replaced=()):
    _refuse(without_number(db, actor, [policy], replaced))


def refuse_return():
    _refuse(True, NO_NUMBER_RETURN)


def _broader(rows):
    """The rules a personal limit can be an exception to: they bind the whole department and can be read."""
    return [rule for row in rows if judgeable(row) and (rule := rule_in_force(row)) is not None]


def require_personal_number(db, department_id, rule):
    """Refuse a personal limit without a number, unless it is an exception to a department rule that has one."""
    if missing_from(rule) is not None and lines_limit_nothing(rule, day := today(db, department_id)):
        from .duty_relative import department_rows
        policies, _ = department_rows(db, department_id, ('active',), facts=False)
        rules = _broader(seeded_rows(db, [row for row in policies if judgeable(row)]))
        _refuse(not any(same_idea(rule, broader) and allows_exception(broader, day) for broader in rules))


def described(policies, facts, seeded=list):
    """(notice, the rules it can be an exception to) of each rule and personal limit without a number, from the department's
    stored rows: a department rule, or the other people's parts of one converted rule. `seeded` adds a rule's seeded lines, asked for only when one may lack its number."""
    found = [(said, []) for row in seeded([row for row in policies if judgeable(row) and notice(row)]) if (said := notice(row))]
    limits = [(row, fact_policy(row)) for row in facts if judgeable(row)]
    if personal := [(said, limit) for row, limit in limits if (said := notice(row))]:
        rules = _broader(seeded([row for row in policies if judgeable(row)]))
        parts = [(source_ids(limit), rule) for _, limit in limits if (rule := rule_in_force(limit)) is not None]
        found += [(said, [rule for rule in rules if same_idea(limit['definition']['rule'], rule)]
                   + [rule for ids, rule in parts if ids & source_ids(limit)]) for said, limit in personal]
    return found


def true_on(found, first, last=None, *, ended=False):
    """The public notices that hold on `first`, the day or a rota's first day: the rule can apply there, and no number is in
    force then or still to come. `last`: the day after a rota's last one. `ended`: also of a rule that is over."""
    return [{key: value for key, value in said.items() if key != 'missing_from'} for said, exception_to in found
            if (ended or within(said, first, last)) and said['missing_from'] <= str(first)
            and not any(allows_exception(rule, first) for rule in exception_to)]
