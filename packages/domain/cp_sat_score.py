"""Integer arithmetic for the score's 0..1 components (one million ticks per unit).

Ratios and products truncate by less than one tick; coefficients keep the configured
weights exactly, rather than rounding each weighted opportunity independently.
"""
from .recurrence import active_absence_closure_policies, counts_in_workload_targets, inactive
from fractions import Fraction
from math import gcd, lcm

from ortools.sat.python import cp_model, cp_model_helper as _cmh
from .score_normalization import PREFERENCE_MEAN, PREFERENCE_WORST, SCORE_SCALE, share_satisfaction, rule_normalization, rule_loss, workload_normalization, workload_limit, workload_costs, coverage_satisfaction, reduced_component_weights


def _linear_sum(terms):
    if not terms:
        return 0
    if len(terms) == 1:
        return terms[0]
    if all(type(t) is int for t in terms):
        return sum(terms)
    return cp_model.LinearExpr.sum(terms)


def _weighted_sum(pairs):
    vars_list, coeffs_list, const = [], [], 0
    for weight, expr in pairs:
        if not weight:
            continue
        if type(expr) is int:
            const += weight * expr
        else:
            vars_list.append(expr)
            coeffs_list.append(weight)
    if not vars_list:
        return const
    total = cp_model.LinearExpr.weighted_sum(vars_list, coeffs_list)
    return total + const if const else total


class _NoopConstraint:
    def only_enforce_if(self, *_args):
        return self

    def with_name(self, *_args):
        return self


_NOOP_CONSTRAINT = _NoopConstraint()


class DryRunScoreModel:
    """Zero-clone proxy for recording footer score_program ops without duplicating base constraints."""

    _dry_run = True

    def __init__(self, base_model, prefix_size=None):
        self.proto = base_model.proto
        self._scratch = cp_model.CpModel()
        self._next_index = len(base_model.proto.variables)
        self._score_domains = dict(getattr(base_model, '_score_domains', ()))

    def new_int_var(self, lb, ub, name=''):
        idx = self._next_index
        self._next_index = idx + 1
        self._score_domains[idx] = (lb, ub)
        return _cmh.IntVar(self._scratch.proto, idx)

    def new_bool_var(self, name=''):
        return self.new_int_var(0, 1, name)

    def new_constant(self, value):
        return self.new_int_var(value, value, '')

    def _noop(self, *args, **kwargs):
        return _NOOP_CONSTRAINT

    add = add_linear_constraint = add_max_equality = add_min_equality = _noop
    add_division_equality = add_modulo_equality = add_multiplication_equality = _noop
    add_abs_equality = add_bool_or = add_bool_and = add_automaton = _noop


class ScorePrecisionError(ValueError):
    pass


def begin_score_program(model, prefix_size=None):
    """Record exact derived arithmetic; base decision values come only from the checked prefix."""
    model._score_program = {'prefix_size': len(model.proto.variables) if prefix_size is None else prefix_size,
                            'scale': SCORE_SCALE, 'ops': []}
    return model._score_program


def score_expression(expression, domains=None):
    kind = type(expression)
    if kind is int or kind is dict:
        return expression
    if isinstance(expression, cp_model.IntVar):
        idx = expression.index
        pair = domains.get(idx) if domains is not None else None
        if pair is None:
            domain = expression.domain
            pair = (domain.min(), domain.max())
            if domains is not None:
                domains[idx] = pair
        return pair[0] if pair[0] == pair[1] else {'offset': 0, 'terms': [[idx, 1]]}
    flat = cp_model.FlatIntExpr(expression)
    offset, terms = int(flat.offset), []
    domains_get = domains.get if domains is not None else None
    for variable, coefficient in zip(flat.vars, flat.coeffs):
        idx = variable.index
        pair = domains_get(idx) if domains_get is not None else None
        if pair is None:
            domain = variable.domain
            pair = (domain.min(), domain.max())
            if domains is not None:
                domains[idx] = pair
        low, high = pair
        if low == high:
            offset += coefficient * low
        elif coefficient:
            terms.append([idx, coefficient])
    return {'offset': offset, 'terms': terms} if terms else offset


def finish_score_program(model, components, assigned):
    """Keep root dependencies only; incomplete recording cannot become a displayed score."""
    recorded = getattr(model, '_score_program', None)
    if recorded is None:
        return None
    domains = getattr(model, '_score_domains', None)
    roots = {name: None if pair is None else [score_expression(pair[0], domains), score_expression(pair[1], domains)]
             for name, pair in components.items()}
    assigned = score_expression(assigned, domains)
    goal_cost_checks = recorded.get('goal_cost_checks', [])
    prefix_size = recorded['prefix_size']
    nodes = {row[0]: row for row in recorded['ops']}
    needed = set()
    pending = ([expression for pair in roots.values() if pair is not None for expression in pair]
               + [assigned] + [expression for row in goal_cost_checks for expression in row])
    while pending:
        expression = pending.pop()
        if type(expression) is int:
            continue
        for index, _ in expression['terms']:
            if 0 <= index < prefix_size or index in needed:
                continue
            node = nodes.get(index)
            if node is None:
                return None
            needed.add(index)
            for operand in node[2]:
                if type(operand) is dict:
                    o_terms = operand['terms']
                    if len(o_terms) == 1:
                        o_idx = o_terms[0][0]
                        if 0 <= o_idx < prefix_size or o_idx in needed:
                            continue
                    pending.append(operand)
    ops, seen = [], set()
    for output, operation, operands in recorded['ops']:
        if output not in needed:
            continue
        if output in seen:
            return None
        for expression in operands:
            if type(expression) is dict:
                o_terms = expression['terms']
                if len(o_terms) == 1:
                    o_idx = o_terms[0][0]
                    if not (0 <= o_idx < prefix_size or o_idx in seen):
                        return None
                else:
                    for index, _ in o_terms:
                        if not (0 <= index < prefix_size or index in seen):
                            return None
        ops.append([output, operation, operands])
        seen.add(output)
    return {'prefix_size': prefix_size, 'scale': SCORE_SCALE,
            'ops': ops, 'components': roots, 'assigned': assigned, 'goal_cost_checks': goal_cost_checks}


def fractional_scale(factors, *, relative_unit=10_000):
    """Integer coefficients with exact fractions and bounded relative error for floats."""
    factors = [(Fraction(str(factor)) if isinstance(factor, float) else Fraction(factor), isinstance(factor, float))
               for factor in factors]
    scale = lcm(*(factor.denominator for factor, approximate in factors if not approximate))
    costs = {factor for factor, approximate in factors if approximate and factor}
    # Repeating costs must not inflate every other coefficient or erase a small positive cost.
    while any(abs(round(cost * scale) - cost * scale) * relative_unit > abs(cost * scale) for cost in costs):
        if scale * 10 > 10**12:
            return None
        scale *= 10
    return [round(factor * scale) for factor, _ in factors]


class ScoreModel:
    def __init__(self, model, settings=None):
        self.model = model
        self.settings = settings or {}
        # Domains stay fixed throughout compilation; shortlist narrowing begins only after scoring is built.
        if not hasattr(model, '_score_domains'):
            model._score_domains = {}
        if not hasattr(model, '_score_var_exprs'):
            model._score_var_exprs = {}
        self.domains = model._score_domains
        self.var_exprs = model._score_var_exprs

    def record(self, output, operation, operands):
        program = getattr(self.model, '_score_program', None)
        if program is not None:
            domains = self.domains
            var_exprs = self.var_exprs
            int_var = cp_model.IntVar
            encoded = []
            for x in operands:
                kind = type(x)
                if kind is int or kind is dict:
                    encoded.append(x)
                elif isinstance(x, int_var):
                    idx = x.index
                    pair = domains.get(idx)
                    if pair is None:
                        domain = x.domain
                        pair = domains[idx] = (domain.min(), domain.max())
                    if pair[0] == pair[1]:
                        encoded.append(pair[0])
                    else:
                        expr = var_exprs.get(idx)
                        if expr is None:
                            expr = var_exprs[idx] = {'offset': 0, 'terms': [[idx, 1]]}
                        encoded.append(expr)
                else:
                    encoded.append(score_expression(x, domains))
            program['ops'].append([output.index, operation, encoded])

    def temporary(self, operation, operands):
        """Negative registers are metadata only; no native variable or constraint is added."""
        program = self.model._score_program
        index = -len(program['ops']) - 1
        domains = self.domains
        program['ops'].append([index, operation, [score_expression(x, domains) for x in operands]])
        return {'offset': 0, 'terms': [[index, 1]]}

    def variable_bounds(self, variable):
        index = variable.index
        cached = self.domains.get(index)
        if cached is None:
            domain = variable.domain
            cached = self.domains[index] = (domain.min(), domain.max())
        return cached

    def bounds(self, expression):
        if type(expression) is int:
            return expression, expression
        if isinstance(expression, cp_model.IntVar):
            return self.variable_bounds(expression)
        flat = cp_model.FlatIntExpr(expression)
        low = high = flat.offset
        domains = self.domains
        for variable, coefficient in zip(flat.vars, flat.coeffs):
            idx = variable.index
            pair = domains.get(idx)
            if pair is None:
                domain = variable.domain
                pair = domains[idx] = (domain.min(), domain.max())
            a, b = pair
            if coefficient >= 0:
                low += coefficient * a
                high += coefficient * b
            else:
                low += coefficient * b
                high += coefficient * a
        return low, high

    def var(self, expression, low=None, high=None, name='score'):
        if isinstance(expression, int):
            return expression
        original = self.bounds(expression)
        if low is None or high is None:
            low, high = original
        if original[0] == original[1]:
            return original[0]
        if isinstance(expression, cp_model.IntVar) and low <= original[0] and original[1] <= high:
            return expression
        if max(abs(low), abs(high)) >= 2**62:
            raise ScorePrecisionError('Score quantity exceeds supported integer precision')
        value = self.model.new_int_var(low, high, name)
        self.domains[value.index] = (low, high)
        self.model.add(value == expression)
        self.record(value, 'linear', [expression])
        return value

    def maximum(self, expressions, bound=SCORE_SCALE):
        bounded = [(x, self.bounds(x)) for x in expressions] or [(0, (0, 0))]
        expressions = [low if low == high else x for x, (low, high) in bounded]
        if all(isinstance(x, int) for x in expressions):
            return max(expressions)
        if len(expressions) == 1:
            return expressions[0]
        low = max(low for _, (low, _) in bounded)
        if bound >= 2**62:
            raise ScorePrecisionError('Score quantity exceeds supported integer precision')
        lo_val = max(0, low)
        value = self.model.new_int_var(lo_val, bound, 'score_max')
        self.domains[value.index] = (lo_val, bound)
        self.model.add_max_equality(value, expressions)
        self.record(value, 'max', expressions)
        return value

    def minimum(self, expressions, bound=SCORE_SCALE):
        bounded = [(x, self.bounds(x)) for x in expressions]
        expressions = [low if low == high else x for x, (low, high) in bounded]
        if all(isinstance(x, int) for x in expressions):
            return min(expressions)
        low = min(low for _, (low, _) in bounded)
        high = min(high for _, (_, high) in bounded)
        if low == high:
            return low
        # Constant ceilings above every possible minimum cannot change the result.
        live_high = min(high for _, (low, high) in bounded if low != high)
        expressions = [x for x in expressions if not isinstance(x, int) or x < live_high]
        if len(expressions) == 1:
            return expressions[0]
        hi_val = min(bound, high)
        value = self.model.new_int_var(low, hi_val, 'score_min')
        self.domains[value.index] = (low, hi_val)
        self.model.add_min_equality(value, expressions)
        self.record(value, 'min', expressions)
        return value

    def any(self, expressions):
        live, minimum = [], 0
        domains = self.domains
        int_var = cp_model.IntVar
        dry_run = getattr(self.model, '_dry_run', False)
        all_bool = not dry_run
        all_int = True
        for expression in expressions:
            if type(expression) is int:
                low = high = expression
                is_bool_var = False
            elif isinstance(expression, int_var):
                idx = expression.index
                pair = domains.get(idx)
                if pair is None:
                    domain = expression.domain
                    pair = domains[idx] = (domain.min(), domain.max())
                low, high = pair
                is_bool_var = pair == (0, 1) or (all_bool and expression.is_boolean)
            else:
                low, high = self.bounds(expression)
                is_bool_var = False
            if low == 1:
                return 1
            if high:
                if low == high:
                    live.append(low)
                    all_bool = False
                else:
                    live.append(expression)
                    all_int = False
                    if all_bool and not is_bool_var:
                        all_bool = False
                if low > minimum:
                    minimum = low
        if not live:
            return 0
        if all_int:
            return max(live)
        if len(live) == 1:
            return live[0]
        value = self.model.new_int_var(minimum, 1, 'score_max')
        self.domains[value.index] = (minimum, 1)
        if not dry_run:
            if all_bool:
                # Binary OR fits one row; wider presence keeps Boolean clauses.
                if len(live) == 2:
                    self.model.add_linear_constraint(2 * value - live[0] - live[1], 0, 1)
                else:
                    self.model.add_bool_or(live).only_enforce_if(value)
                    self.model.add_bool_and([x.Not() for x in live]).only_enforce_if(value.Not())
            else:
                self.model.add_max_equality(value, live)
        program = getattr(self.model, '_score_program', None)
        if program is not None:
            if all_bool:
                var_exprs = self.var_exprs
                program['ops'].append([value.index, 'max', [
                    var_exprs[x.index] if x.index in var_exprs
                    else var_exprs.setdefault(x.index, {'offset': 0, 'terms': [[x.index, 1]]})
                    for x in live
                ]])
            else:
                self.record(value, 'max', live)
        return value

    def positive(self, expression):
        if isinstance(expression, int):
            return int(expression > 0)
        low, high = self.bounds(expression)
        if high <= 0 or low > 0:
            return int(low > 0)
        if (low, high) == (0, 1):
            return expression
        value = self.model.new_bool_var('score_present')
        self.domains[value.index] = (0, 1)
        if not getattr(self.model, '_dry_run', False):
            self.model.add(expression > 0).only_enforce_if(value)
            self.model.add(expression <= 0).only_enforce_if(value.Not())
        self.record(value, 'positive', [expression])
        return value

    def ratio(self, numerator, denominator, bound=SCORE_SCALE):
        if isinstance(numerator, int) and isinstance(denominator, int):
            return min(bound, SCORE_SCALE * numerator // max(1, denominator))
        if isinstance(denominator, int) and denominator > 0:
            flat = cp_model.FlatIntExpr(numerator)
            if all(value * SCORE_SCALE % denominator == 0 for value in [flat.offset, *flat.coeffs]):
                scaled_coeffs = [coefficient * SCORE_SCALE // denominator for coefficient in flat.coeffs]
                exact = (flat.offset * SCORE_SCALE // denominator
                         + (cp_model.LinearExpr.weighted_sum(list(flat.vars), scaled_coeffs) if flat.vars else 0))
                low, high = self.bounds(exact)
                if 0 <= low <= high <= bound:
                    return exact
        numerator = self.var(numerator)
        denominator = self.var(denominator)
        _, top = self.bounds(numerator)
        denominator = self.maximum([1, denominator], max(1, self.bounds(denominator)[1]))
        if isinstance(numerator, int) and isinstance(denominator, int):
            return min(bound, SCORE_SCALE * numerator // denominator)
        if self.bounds(denominator)[1] >= 2**62:
            raise ScorePrecisionError('Score quantity exceeds supported integer precision')
        if top * SCORE_SCALE >= 2**62:
            high = self.bounds(denominator)[1]
            if high * 1_000 >= 2**62:
                raise ScorePrecisionError('Score quantity exceeds supported integer precision')
            # Long division preserves all million ticks without scaling the large numerator at once.
            raw = self.minimum([bound, self.divide(numerator, denominator, top)], bound)
            remainder = numerator
            for _ in range(2):
                rest = self.model.new_int_var(0, min(self.bounds(remainder)[1], high - 1), 'score_remainder')
                self.model.add_modulo_equality(rest, remainder, denominator)
                self.record(rest, 'mod', [remainder, denominator])
                remainder = 1_000 * rest
                digit = self.model.new_int_var(0, 999, 'score_digit')
                self.model.add_division_equality(digit, remainder, denominator)
                self.record(digit, 'div', [remainder, denominator])
                raw = self.minimum([bound, 1_000 * raw + digit], bound)
            return raw
        raw = self.model.new_int_var(0, max(0, top * SCORE_SCALE), 'score_ratio')
        self.model.add_division_equality(raw, SCORE_SCALE * numerator, denominator)
        self.record(raw, 'div', [SCORE_SCALE * numerator, denominator])
        return self.minimum([bound, raw], bound)

    def product(self, left, right):
        if isinstance(left, int) and isinstance(right, int):
            return left * right // SCORE_SCALE
        product = self.model.new_int_var(0, SCORE_SCALE ** 2, 'score_product')
        self.model.add_multiplication_equality(product, [left, right])
        self.record(product, 'mul', [left, right])
        value = self.model.new_int_var(0, SCORE_SCALE, 'score_product_scaled')
        self.model.add_division_equality(value, product, SCORE_SCALE)
        self.record(value, 'div', [product, SCORE_SCALE])
        return value

    def mean(self, items):
        items = [(Fraction(str(weight)), loss) for weight, loss in items if weight]
        unit = lcm(*(weight.denominator for weight, _ in items))
        weights = [(int(weight * unit), loss) for weight, loss in items]
        # Losses already have SCORE_SCALE ticks, so cancel that factor before dividing.
        numerator = self.var(_weighted_sum(weights))
        total = sum(weight for weight, _ in weights) or 1
        if isinstance(numerator, int):
            return numerator // total
        value = self.model.new_int_var(0, SCORE_SCALE, 'score_mean')
        self.model.add_division_equality(value, numerator, total)
        self.record(value, 'div', [numerator, total])
        return value

    def share_loss(self, mean, worst):
        return SCORE_SCALE - share_satisfaction(mean, worst, unit=SCORE_SCALE,
                                               emphasis=self.settings.get('fairness_worst_off_emphasis', 0.5),
                                               multiply=self.product, divide=self.divide)

    def preferences_loss(self, mean, worst):
        return self.mean([(self.settings.get('preferences_mean_weight', PREFERENCE_MEAN), mean),
                          (self.settings.get('preferences_worst_weight', PREFERENCE_WORST), worst)])

    def divide(self, numerator, denominator, bound=SCORE_SCALE):
        numerator, denominator = self.var(numerator), self.var(denominator)
        denominator = self.maximum([1, denominator], max(1, self.bounds(denominator)[1]))
        if isinstance(numerator, int) and isinstance(denominator, int):
            return numerator // denominator
        if self.bounds(denominator)[1] >= 2**62:
            raise ScorePrecisionError('Score quantity exceeds supported integer precision')
        value = self.model.new_int_var(0, bound, 'score_divide')
        self.model.add_division_equality(value, numerator, denominator)
        self.record(value, 'div', [numerator, denominator])
        return value


def weighted_component(model, components, weights, tie_multiplier=1):
    """Return lexicographic loss parts and scale, preserving component-tick ordering.

    GCD reduction is exact for every active subset. Distinct N/D ratios differ by
    at least 1/(D1*D2), so K=floor(H**2*N/D), H=max(D), preserves strict order
    and exact ties. If K or its intermediates/tie-break would exceed int64, long
    division returns [K//H, K%H] instead. With five weights <=1,000,000, long
    division intermediates are <=max(SCORE_SCALE*H, H**2), not SCORE_SCALE*H**3.
    Optimize parts in order, applying the assignment tie-break only to the last.
    """
    q = ScoreModel(model)
    weights = reduced_component_weights(weights)
    numerator = denominator = 0
    for name, (loss, present) in components.items():
        weight = weights[name]
        if not weight or not q.bounds(present)[1]:
            continue
        gated = q.minimum([loss, SCORE_SCALE * present])
        numerator += weight * gated
        denominator += weight * present
    low, high = q.bounds(denominator)
    if not high:
        return [0], SCORE_SCALE
    if low == high:
        # Objective offsets are doubles; keep large constant losses in an integer variable.
        loss = model.new_int_var(0, SCORE_SCALE * high, 'score_weighted')
        model.add(loss == numerator)
        q.record(loss, 'linear', [numerator])
        return [loss], SCORE_SCALE * high
    scale = high ** 2
    if SCORE_SCALE * scale * max(high, tie_multiplier) + tie_multiplier - 1 < 2**62:
        return [q.divide(scale * numerator, denominator, SCORE_SCALE * scale)], SCORE_SCALE * scale
    denominator = q.maximum([1, denominator], high)
    numerator = q.var(numerator)
    whole = q.divide(numerator, denominator)
    remainder = model.new_int_var(0, high - 1, 'score_remainder')
    model.add_modulo_equality(remainder, numerator, denominator)
    q.record(remainder, 'mod', [numerator, denominator])
    first = q.divide(high * remainder, denominator, high - 1)
    next_remainder = model.new_int_var(0, high - 1, 'score_remainder')
    model.add_modulo_equality(next_remainder, high * remainder, denominator)
    q.record(next_remainder, 'mod', [high * remainder, denominator])
    last = q.divide(high * next_remainder, denominator, high - 1)
    return [q.var(high * whole + first, 0, SCORE_SCALE * high), last], SCORE_SCALE * scale


def coverage_component(model, rows, factor=0.25, *, check=None):
    """Headcount/target coverage from the compiler's existing eligible interval counts."""
    q = ScoreModel(model)
    check = check or (lambda: None)
    rows = [row for row in rows if row[1] or any(row[2])]
    unit = gcd(*(duration for _, _, _, duration in rows)) or 1
    required, gaps, desired, wanted = 0, [], [], []
    for cover, minimum, targets, duration in rows:
        check()
        duration //= unit
        required += minimum * duration
        if minimum:
            gaps.append(duration * q.maximum([0, minimum - cover], minimum))
        for target in targets:
            missing = q.maximum([0, target - cover], target)
            # Headcount gaps retain target findings as derived details, outside the score.
            active = q.minimum([q.positive(missing), q.positive(cover - minimum + 1)], 1)
            desired.append(duration * q.minimum([missing, target * active], target))
            wanted.append(duration * target * active)
    unfilled = q.ratio(_linear_sum(gaps), required) if required else 0
    short = q.ratio(_linear_sum(desired), required or _linear_sum(wanted)) if desired else 0
    value = coverage_satisfaction(unfilled, short, factor=factor, unit=SCORE_SCALE, multiply=q.product, divide=q.divide)
    return SCORE_SCALE - value, 1 if required else q.positive(_linear_sum(desired))


def rule_component(model, data, choices, participants, breaches, quota_items, strengths, *, combination_losses=None):
    check = data.get('_check_budget', lambda: None)
    q = ScoreModel(model)
    num_pairs = []
    for key, flags in breaches.items():
        check()
        num_pairs.append((SCORE_SCALE * strengths[key[0][4]], q.any(flags)))
    for key, losses in (combination_losses or {}).items():
        check()
        num_pairs.append((strengths[key[0][4]], q.maximum(losses)))
    # Quota rows have a fixed audience and retain their fractional losses.
    for weight, loss, _ in quota_items:
        num_pairs.append((weight, loss))
    numerator = _weighted_sum(num_pairs)
    denominator = rule_normalization(data, strengths, [weight for weight, _, _ in quota_items])
    return rule_loss(numerator, denominator, unit=SCORE_SCALE,
                     clip=lambda value, bound: q.minimum([value, bound], bound), divide=q.divide), int(denominator > 0)


def workload_component(model, data, choices, participants, measure, *, policy=None):
    """Fixed cover budget and audience; only overload above the equal share loses points."""
    from datetime import timedelta
    from math import gcd
    from functools import reduce
    from collections import defaultdict
    from .time import aware

    check = data.get('_check_budget', lambda: None)
    from .fairness import goal_applies, workload_parameters

    q = ScoreModel(model, (data.get('generation_options') or {}).get('scoring'))
    parameters = workload_parameters(data, policy) if policy is not None else None
    people, demand = ((parameters['people'], parameters['demand']) if parameters is not None
                      else workload_normalization(data, measure))
    if not (parameters['present'] if parameters is not None else len(people) > 1):
        return 0, 0
    if not demand:
        return 0, 1
    shifts = {shift['id']: shift for shift in data['shifts']}
    closure_policies = active_absence_closure_policies(data)
    quantities = {}
    focus = set(data['focus_ids'])
    active_shifts = {sid: (shift, aware(shift['start']), aware(shift['end']))
                     for sid, shift in shifts.items()
                     if sid in focus and counts_in_workload_targets(data, shift, policies=closure_policies)}
    aug_choices, aug_participants = choices, participants
    closed_counted = [s for s, _, _ in active_shifts.values() if inactive(s) and s.get('participants')]
    if closed_counted:
        const_one = model.new_constant(1)
        aug_choices = dict(choices)
        aug_participants = dict(participants)
        for s in closed_counted:
            for p in s['participants']:
                key = (s['id'], p['person_id'])
                if key not in aug_choices:
                    aug_choices[key] = const_one
                    aug_participants[key] = p
    one_us = timedelta(microseconds=1)
    if policy is not None:
        from .validation import person_free
        sources = policy.get('_balance_sources') or [policy]
        goal_pf = (not policy.get('_balance_people') and all(
            src['definition']['rule'].get('period') != 'block' and person_free(src['definition']['scope'])
            for src in sources))
        goal_cache = {} if goal_pf else None
    else:
        goal_cache = None
    people_set = set(people)
    is_duties = measure == 'duties'
    for idx_p, (key, p) in enumerate(aug_participants.items()):
        if idx_p & 255 == 0:
            check()
        sid, pid = key
        if pid not in people_set:
            continue
        info = active_shifts.get(sid)
        if info is None:
            continue
        shift, sa, sb = info
        pa = sa if p['start'] == shift['start'] else aware(p['start'])
        pb = sb if p['end'] == shift['end'] else aware(p['end'])
        if policy is not None:
            if goal_cache is not None:
                gkey = (sid, pa, pb)
                ok = goal_cache.get(gkey)
                if ok is None:
                    ok = goal_cache[gkey] = goal_applies(data, policy, pid, shift, pa, pb)
                if not ok:
                    continue
            elif not goal_applies(data, policy, pid, shift, pa, pb):
                continue
        quantities[key] = 1 if is_duties else (pb - pa) // one_us
    limits = parameters['limits'] if parameters is not None else dict.fromkeys(people, workload_limit(data, measure, people, demand))
    scale = lcm(Fraction(demand).denominator, *(Fraction(limit).denominator for limit in limits.values()))
    unit = reduce(gcd, [int(demand * scale), *(int(limit * scale) for limit in limits.values()),
                        *(amount * scale for amount in quantities.values())]) or 1
    demand = int(demand * scale) // unit
    limits = {pid: int(limit * scale) // unit for pid, limit in limits.items()}
    quantities = {key: amount * scale // unit for key, amount in quantities.items()}
    bounds = {pid: [0, 0] for pid in people}
    for key, amount in quantities.items():
        low, high = q.bounds(aug_choices[key])
        bounds[key[1]][0] += min(amount * low, amount * high)
        bounds[key[1]][1] += max(amount * low, amount * high)
    if all(low == high == 0 for low, high in bounds.values()):
        return 0, 1
    n = len(people)
    spans = [demand, n * demand, *limits.values(), *quantities.values(),
             *(n * value for pair in bounds.values() for value in pair), *(n * limit for limit in limits.values()),
             sum(max(0, n * (bounds[pid][1] - limits[pid])) for pid in people)]
    if any(abs(value) >= 2**62 for value in spans):
        raise ScorePrecisionError('Score quantity exceeds supported integer precision')
    terms = defaultdict(list)
    for key, amount in quantities.items():
        check()
        terms[key[1]].append((amount, aug_choices[key]))
    loads = {pid: q.var(_weighted_sum(terms[pid]), name='score_workload') for pid in people}
    variation, costs = workload_costs(
        loads, demand, limits,
        positive=lambda x: q.maximum([0, x], max(0, q.bounds(x)[1])), ratio=q.ratio)
    return q.share_loss(variation, q.maximum(costs.values())), 1


def stability_component(model, snapshot, choices, overtime, leads, *, participants=None):
    from .score import flags, publication_baseline
    check = snapshot.get('_check_budget', lambda: None)
    q = ScoreModel(model)
    published = 'score_baseline' in snapshot
    if published:
        baseline = publication_baseline(snapshot)
        if baseline is None:
            return 0, 0, None
    else:
        baseline = {(s['id'], p['person_id']): flags(p) for s in snapshot['shifts']
                    if s['id'] in snapshot['focus_ids'] and not inactive(s) for p in s['participants']}
    changed = []
    for key, (lead, ot) in baseline.items():
        check()
        choice = choices.get(key, 0)
        differences = [1 - choice]
        for before, terms, field in ((ot, overtime, 'overtime'), (lead, leads, 'team_lead')):
            if key in terms:
                differences.append(choice - terms[key] if before else terms[key])
            elif published and participants is not None and before != bool(participants.get(key, {}).get(field)):
                # Publication flags can differ even when today's flag has no decision variable.
                differences.append(choice)
        changed.append(q.any(differences))
    return q.ratio(_linear_sum(changed), len(baseline)), 1, baseline
