"""Contracts for banned bearing swap rules, duplicate-key conflicts, and scene gating."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from bearing_alias_search.load_compat_scorer.contracts import ScoredBearingCandidate


@dataclass(frozen=True)
class BannedSwapRule:
    source_code: str
    target_code: str
    scene: str
    decision: str
    max_temp_c: int
    standard: str
    reason: str

    @property
    def rule_key(self) -> str:
        return f"{self.source_code.upper()}=>{self.target_code.upper()}@{self.scene.lower()}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_key": self.rule_key,
            "source_code": self.source_code.upper(),
            "target_code": self.target_code.upper(),
            "scene": self.scene.lower(),
            "decision": self.decision.upper(),
            "max_temp_c": self.max_temp_c,
            "standard": self.standard.upper(),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RuleConflictRecord:
    rule_key: str
    kept_standard: str
    kept_decision: str
    dropped_standard: str
    dropped_decision: str
    resolution_reason: str
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_key": self.rule_key,
            "kept_standard": self.kept_standard,
            "kept_decision": self.kept_decision,
            "dropped_standard": self.dropped_standard,
            "dropped_decision": self.dropped_decision,
            "resolution_reason": self.resolution_reason,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class RuleImportReport:
    imported_count: int
    conflict_count: int
    conflicts: tuple[RuleConflictRecord, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "imported_count": self.imported_count,
            "conflict_count": self.conflict_count,
            "conflicts": [item.to_dict() for item in self.conflicts],
        }


@dataclass(frozen=True)
class BlockedCandidateNotice:
    sku_id: str
    canonical_code: str
    scene: str
    block_source: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "canonical_code": self.canonical_code,
            "scene": self.scene,
            "block_source": self.block_source,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class GateEvaluationResult:
    scene: str
    approved: tuple[ScoredBearingCandidate, ...]
    blocked: tuple[BlockedCandidateNotice, ...]
    active_conflict_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene": self.scene,
            "approved_count": len(self.approved),
            "blocked_count": len(self.blocked),
            "active_conflict_count": self.active_conflict_count,
            "approved": [cand.to_dict() for cand in self.approved],
            "blocked": [notice.to_dict() for notice in self.blocked],
        }
