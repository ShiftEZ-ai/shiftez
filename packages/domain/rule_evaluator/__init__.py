"""Pure, single-source rule evaluation contracts and consumer adapters."""
from .adapters import (evaluate_proposal_impact, evaluate_rule_reach, evaluate_schedule_rules, evaluate_staffing_pool,
                       validation_staffing_diagnostics)
from .models import (EVALUATOR_CONTRACT_VERSION, ProposalImpactResult, RuleEvaluationSnapshot,
                     RuleReachResult, ScheduleRulesResult, StaffingFunnelResult, input_fingerprint)
from .resolver import (canonical_person_tags, effective_day_for_ui, resolve_population,
                       resolve_priority_tiers, rule_effective_severity, valid_dates, within_dates)
__all__ = [
    "EVALUATOR_CONTRACT_VERSION", "ProposalImpactResult", "RuleEvaluationSnapshot", "RuleReachResult",
    "ScheduleRulesResult", "StaffingFunnelResult", "canonical_person_tags", "effective_day_for_ui",
    "evaluate_proposal_impact", "evaluate_rule_reach", "evaluate_schedule_rules", "evaluate_staffing_pool",
    "input_fingerprint", "resolve_population", "resolve_priority_tiers", "rule_effective_severity",
    "valid_dates", "validation_staffing_diagnostics", "within_dates",
]
