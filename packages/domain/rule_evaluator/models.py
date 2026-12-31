"""Immutable contracts for the shared rule evaluator."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from hashlib import sha256
import json
from typing import Any, Mapping

EVALUATOR_CONTRACT_VERSION = "wave-c1-a.v1"


class FrozenDict(dict):
    """A recursively frozen, dict-compatible value for domain snapshot inputs."""

    def _immutable(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError("rule evaluator snapshots are immutable")

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = _immutable

    def __deepcopy__(self, memo: dict[int, Any]) -> "FrozenDict":
        return self


def freeze(value: Any) -> Any:
    if isinstance(value, FrozenDict):
        return value
    if isinstance(value, Mapping):
        return FrozenDict({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze(item) for item in value)
    return value


def thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return {thaw(item) for item in value}
    return value


def _canonical(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _canonical(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_canonical(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def input_fingerprint(*, people_period: Any, calendar_snapshot: Any, rule_set: Any,
                      target_window: Any, evaluator_contract_version: str) -> str:
    payload = _canonical({
        "evaluator_contract_version": evaluator_contract_version,
        "people_period": people_period,
        "calendar_snapshot": calendar_snapshot,
        "rule_set": rule_set,
        "target_window": target_window,
    })
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode()
    return sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class RuleEvaluationSnapshot:
    """Versioned, immutable inputs shared by every rule consumer."""

    people_period: Any
    calendar_snapshot: Any
    rule_set: Any
    target_window: Any
    input_fingerprint: str | None = field(default=None)
    evaluator_contract_version: str = EVALUATOR_CONTRACT_VERSION

    def __post_init__(self) -> None:
        for name in ("people_period", "calendar_snapshot", "rule_set", "target_window"):
            object.__setattr__(self, name, freeze(getattr(self, name)))
        computed = input_fingerprint(
            people_period=self.people_period,
            calendar_snapshot=self.calendar_snapshot,
            rule_set=self.rule_set,
            target_window=self.target_window,
            evaluator_contract_version=self.evaluator_contract_version,
        )
        if self.input_fingerprint is not None and self.input_fingerprint != computed:
            raise ValueError("input_fingerprint does not match the snapshot inputs")
        object.__setattr__(self, "input_fingerprint", computed)

    @classmethod
    def from_inputs(cls, people_period: Any, calendar_snapshot: Any, rule_set: Any,
                    target_window: Any, *, evaluator_contract_version: str = EVALUATOR_CONTRACT_VERSION) -> "RuleEvaluationSnapshot":
        return cls(people_period, calendar_snapshot, rule_set, target_window,
                   evaluator_contract_version=evaluator_contract_version)

    @property
    def version(self) -> str:
        return self.evaluator_contract_version

    def domain_data(self) -> dict[str, Any]:
        """Return a private mutable copy suitable for existing domain primitives."""
        data = thaw(self.people_period)
        if not isinstance(data, dict):
            data = {"people": data}
        calendar = thaw(self.calendar_snapshot)
        if isinstance(calendar, Mapping):
            merged = {**calendar, **data}
        else:
            merged = data
        return merged


@dataclass(frozen=True, slots=True)
class RuleReachResult:
    matched_person_ids: frozenset[str]
    entry_reach: int
    check_reach: int
    effective_day: date | None
    priority_tiers: tuple[frozenset[str], ...] = ()
    input_fingerprint: str = ""
    mandatory_severity: str | None = None


@dataclass(frozen=True, slots=True)
class StaffingFunnelResult:
    matched_person_ids: frozenset[str]
    eligible_person_ids: frozenset[str]
    priority_tiers: tuple[frozenset[str], ...]
    matched_reach: int
    after_category: int
    after_tag_tiers: int
    after_service_eligibility: int
    after_duty_type: int
    after_availability: int
    input_fingerprint: str = ""
    shortfall: int = 0
    mandatory_severity: str | None = None
    _stage_sets: tuple[tuple[str, frozenset[str]], ...] = ()

    @property
    def pool_shortfall(self) -> bool:
        return self.shortfall > 0

    @property
    def stage_counts(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in (
            "matched_reach", "after_category", "after_tag_tiers", "after_service_eligibility",
            "after_duty_type", "after_availability")}

    @property
    def dropoff_counts(self) -> dict[str, int]:
        counts = self.stage_counts
        names = tuple(counts)
        return {name: counts[names[index - 1]] - counts[name] if index else 0
                for index, name in enumerate(names)}

    def people_at(self, stage: str) -> frozenset[str]:
        return dict(self._stage_sets)[stage]


@dataclass(frozen=True, slots=True)
class ProposalImpactResult:
    baseline: RuleReachResult
    proposed: RuleReachResult
    added_person_ids: frozenset[str]
    removed_person_ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class ScheduleRulesResult:
    findings: tuple[Any, ...] = ()
    explanation_evidence: tuple[Any, ...] = ()
    mandatory_kinds: frozenset[str] = frozenset()
    input_fingerprint: str = ""
    raw: Any = None
