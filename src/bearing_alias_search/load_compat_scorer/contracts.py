"""Contracts for RRF/quantile heterogeneous score fusion and IPS position-bias correction."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from bearing_alias_search.bearing_inverted.contracts import BearingSkuRecord


@dataclass(frozen=True)
class ChannelScoreBreakdown:
    lexical_rank: int
    load_rank: int
    dimension_rank: int
    lexical_quantile: float
    load_quantile: float
    dimension_quantile: float
    rrf_component: float
    quantile_component: float
    ips_propensity: float
    ips_weight: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "lexical_rank": self.lexical_rank,
            "load_rank": self.load_rank,
            "dimension_rank": self.dimension_rank,
            "lexical_quantile": round(self.lexical_quantile, 6),
            "load_quantile": round(self.load_quantile, 6),
            "dimension_quantile": round(self.dimension_quantile, 6),
            "rrf_component": round(self.rrf_component, 6),
            "quantile_component": round(self.quantile_component, 6),
            "ips_propensity": round(self.ips_propensity, 6),
            "ips_weight": round(self.ips_weight, 6),
        }


@dataclass(frozen=True)
class ScoredBearingCandidate:
    sku: BearingSkuRecord
    fused_score: float
    debiased_score: float
    breakdown: ChannelScoreBreakdown
    matched_terms: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku.sku_id,
            "canonical_code": self.sku.canonical_code,
            "base_series": self.sku.base_series,
            "standard": self.sku.standard,
            "seal": self.sku.seal,
            "clearance": self.sku.clearance,
            "cage": self.sku.cage,
            "max_temp_c": self.sku.max_temp_c,
            "precision_grade": self.sku.precision_grade,
            "bore_mm": self.sku.bore_mm,
            "outer_mm": self.sku.outer_mm,
            "width_mm": self.sku.width_mm,
            "dynamic_load_kn": self.sku.dynamic_load_kn,
            "fused_score": round(self.fused_score, 6),
            "debiased_score": round(self.debiased_score, 6),
            "matched_terms": list(self.matched_terms),
            "breakdown": self.breakdown.to_dict(),
        }


@dataclass(frozen=True)
class ScoringSummary:
    candidates: tuple[ScoredBearingCandidate, ...]
    rrf_k: int
    scale_invariant: bool
    ips_applied: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_count": len(self.candidates),
            "rrf_k": self.rrf_k,
            "scale_invariant": self.scale_invariant,
            "ips_applied": self.ips_applied,
            "candidates": [cand.to_dict() for cand in self.candidates],
        }
