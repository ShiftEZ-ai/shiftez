"""A mandatory limit needs a number: the one refusal every way into force uses, and the stored rules without one."""
from sqlalchemy import Text, cast, or_, select

from apps.api import models as m
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts.schemas import NO_NUMBER, NO_NUMBER_FIX, NO_NUMBER_RETURN
from packages.domain.duty_relative_dates import within
from packages.domain.rule_lines import fact_policy
from packages.domain.rule_numbers import has_number, judgeable, limits_nothing, missing_from, notice, over, same_idea

from .independence import today
from .scoring_defaults import seeded_rows

_POLICY = ('id', 'department_id', 'name', 'kind', 'status', 'active', 'revision', 'starts_on', 'ends_on', 'definition')
_FACT = ('id', 'department_id', 'kind', 'person_id', 'status', 'on', 'starts_on', 'ends_on', 'data')


def _rules(db, policies):
    return [row['definition']['rule'] for row in seeded_rows(db, [record(policy) for policy in policies])]


def _lacks(rule, day):
    return (missing := missing_from(rule)) is not None and missing <= str(day)


def _refuse(refused, message=f'{NO_NUMBER} {NO_NUMBER_FIX}'):
    require(not refused, 'RULE_NUMBER_MISSING', message, 422)


def require_number(db, department_id, rule, replaced=()):
    """Refuse a rule that would come into force, or wait for approval, as a mandatory limit without a number. `replaced`:
    the rules it takes over from. A rule that keeps its number, as almost every one does, is told without a read."""
    if missing_from(rule) is not None:
        _refuse(limits_nothing(rule, today(db, department_id), _rules(db, replaced)))


def check_warnings(db, rule, day, replaced, *, stored):
    """What the rule check says. The approver reads it of any version without a number, also of a new one without a line
    (`stored`); the editor when the change would be refused."""
    said = _lacks(rule, day) and (stored or limits_nothing(rule, day, _rules(db, replaced)))
    return [{'kind': 'no_number', 'message': NO_NUMBER}] if said else []


def without_number(db, department_id, policies, replaced=()):
    """The earlier versions that would come back in force as limits without a number. One that is over limits nobody."""
    policies = [policy for policy in policies if missing_from(policy.definition['rule']) is not None]
    if not policies:
        return []
    day, gone = today(db, department_id), _rules(db, replaced)
    return [policy for policy, rule in zip(policies, _rules(db, policies), strict=True)
            if limits_nothing(rule, day, gone) and not over(rule, day)]


def require_restore(db, department_id, policy, replaced=()):
    _refuse(without_number(db, department_id, [policy], replaced))


def refuse_return():
    _refuse(True, NO_NUMBER_RETURN)


def _in_force(db, department_id):
    return _rules(db, db.scalars(select(m.Policy).where(
        m.Policy.department_id == department_id, m.Policy.status == 'active', m.Policy.active.is_(True))).all())


def require_personal_number(db, department_id, rule):
    """Refuse a personal limit without a number, unless it is an exception to a department rule that has one."""
    if missing_from(rule) is not None and limits_nothing(rule, day := today(db, department_id)):
        _refuse(not any(same_idea(rule, broader) and has_number(broader, day) for broader in _in_force(db, department_id)))


def described(policies, facts, rules):
    """(notice, the department rules it can be an exception to) of each rule and personal limit without a number. `rules()`:
    the department's rules in force, asked for only when a personal limit needs them."""
    found = [(said, []) for row in policies if judgeable(row) and (said := notice(row))]
    if personal := [(said, row) for row in facts if judgeable(row) and (said := notice(row))]:
        limits = [rule for rule in rules() if judgeable({'definition': {'rule': rule}})]
        found += [(said, [rule for rule in limits if same_idea(fact_policy(row)['definition']['rule'], rule)]) for said, row in personal]
    return found


def true_on(found, first, last=None):
    """The public notices that hold on `first`, the day or a rota's first day: the rule can apply there, and no number is in
    force then or still to come."""
    # `last`: the day after a rota's last one.
    return [{key: value for key, value in said.items() if key != 'missing_from'} for said, exception_to in found
            if within(said, first, last) and said['missing_from'] <= str(first)
            and not any(has_number(rule, first) for rule in exception_to)]


def stored(db, department_id, statuses, person_id=None):
    """In one department, or only one person's own limits."""
    def rows(cls, names, body, *where):
        # The database finds the candidates by text: some line says "no number", or there is no line.
        text = cast(body, Text)
        return [dict(row) for row in db.execute(select(*(getattr(cls, name) for name in names)).where(
            cls.department_id == department_id, cls.status.in_(statuses), *where,
            or_(text.like('%"value": null%'), text.like('%"lines": []%'))).order_by(cls.id)).mappings()]
    own = () if person_id is None else (m.SchedulingFact.person_id == person_id,)
    policies = [] if own else rows(m.Policy, _POLICY, m.Policy.definition, m.Policy.kind == 'catalogue')
    return described(seeded_rows(db, [row for row in policies if judgeable(row)]),
                     rows(m.SchedulingFact, _FACT, m.SchedulingFact.data, *own), lambda: _in_force(db, department_id))
