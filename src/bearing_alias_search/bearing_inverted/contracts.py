"""Contracts for bearing inverted index, batch-invariant vector retrieval, and empty-safe metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BearingSkuRecord:
    sku_id: str
    canonical_code: str
    base_series: str
    standard: str
    brand: str
    bearing_type: str
    bore_mm: float
    outer_mm: float
    width_mm: float
    dynamic_load_kn: float
    static_load_kn: float
    max_temp_c: int
    precision_grade: str
    seal: str
    clearance: str
    cage: str
    aliases: tuple[str, ...]
    hist_avg_position: int
    hist_clicks: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "canonical_code": self.canonical_code,
            "base_series": self.base_series,
            "standard": self.standard,
            "brand": self.brand,
            "bearing_type": self.bearing_type,
            "bore_mm": self.bore_mm,
            "outer_mm": self.outer_mm,
            "width_mm": self.width_mm,
            "dynamic_load_kn": self.dynamic_load_kn,
            "static_load_kn": self.static_load_kn,
            "max_temp_c": self.max_temp_c,
            "precision_grade": self.precision_grade,
            "seal": self.seal,
            "clearance": self.clearance,
            "cage": self.cage,
            "aliases": list(self.aliases),
            "hist_avg_position": self.hist_avg_position,
            "hist_clicks": self.hist_clicks,
        }


@dataclass(frozen=True)
class RetrievalSpecRequest:
    query_id: str
    expanded_tokens: tuple[str, ...]
    canonical_series: str
    required_bore_mm: float | None = None
    required_dynamic_kn: float | None = None
    top_k: int = 8


@dataclass(frozen=True)
class BearingCandidateHit:
    sku: BearingSkuRecord
    bm25_score: float
    vector_cosine: float
    dimension_fit: float
    matched_terms: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku.sku_id,
            "canonical_code": self.sku.canonical_code,
            "bm25_score": round(self.bm25_score, 6),
            "vector_cosine": round(self.vector_cosine, 6),
            "dimension_fit": round(self.dimension_fit, 6),
            "matched_terms": list(self.matched_terms),
        }


@dataclass(frozen=True)
class EmptySafeMetrics:
    status_code: str
    pr_auc: float
    macro_f1: float
    micro_f1: float
    ndcg_at_k: float
    empty_positive_bucket: bool
    empty_query_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "pr_auc": round(self.pr_auc, 6),
            "macro_f1": round(self.macro_f1, 6),
            "micro_f1": round(self.micro_f1, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "empty_positive_bucket": self.empty_positive_bucket,
            "empty_query_count": self.empty_query_count,
        }


@dataclass(frozen=True)
class RetrievalOutcome:
    query_id: str
    status_code: str
    hits: tuple[BearingCandidateHit, ...]
    metrics: EmptySafeMetrics
    query_vector_norm: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "status_code": self.status_code,
            "hit_count": len(self.hits),
            "query_vector_norm": round(self.query_vector_norm, 6),
            "metrics": self.metrics.to_dict(),
            "hits": [hit.to_dict() for hit in self.hits],
        }


@dataclass(frozen=True)
class BatchRetrievalItem:
    query_id: str
    outcome: RetrievalOutcome
