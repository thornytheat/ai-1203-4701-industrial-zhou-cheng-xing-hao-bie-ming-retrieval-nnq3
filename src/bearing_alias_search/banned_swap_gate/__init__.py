"""Banned-swap enforcement gate with duplicate-key conflict attribution and scene blocking."""

from bearing_alias_search.banned_swap_gate.contracts import (
    BannedSwapRule,
    BlockedCandidateNotice,
    GateEvaluationResult,
    RuleConflictRecord,
    RuleImportReport,
)
from bearing_alias_search.banned_swap_gate.service import BannedSwapGateService

__all__ = [
    "BannedSwapGateService",
    "BannedSwapRule",
    "BlockedCandidateNotice",
    "GateEvaluationResult",
    "RuleConflictRecord",
    "RuleImportReport",
]
