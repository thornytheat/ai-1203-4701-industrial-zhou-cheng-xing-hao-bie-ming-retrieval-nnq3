"""Data contracts for bearing suffix rewrite graph and versioned cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class RewriteCycleError(ValueError):
    """Raised when alias rewrite graph contains a directed cycle (TRAP-54)."""

    def __init__(self, cycle_path: list[str]) -> None:
        self.cycle_path = cycle_path
        joined = " -> ".join(cycle_path)
        super().__init__(f"REWRITE_GRAPH_CYCLE_DETECTED: {joined}")


@dataclass(frozen=True)
class RewriteCacheKey:
    code_version: str
    config_hash: str
    lexicon_version_tag: str
    lexicon_content_hash: str
    normalized_query: str

    def as_fingerprint(self) -> str:
        return (
            f"{self.code_version}|{self.config_hash[:12]}|"
            f"{self.lexicon_version_tag}|{self.lexicon_content_hash[:12]}|{self.normalized_query}"
        )


@dataclass(frozen=True)
class RewriteStep:
    source_token: str
    target_token: str
    standard: str
    category: str
    hop_index: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_token": self.source_token,
            "target_token": self.target_token,
            "standard": self.standard,
            "category": self.category,
            "hop_index": self.hop_index,
        }


@dataclass(frozen=True)
class RewriteExpansion:
    raw_query: str
    normalized_query: str
    canonical_series: str
    expanded_tokens: tuple[str, ...]
    steps: tuple[RewriteStep, ...]
    lexicon_version_tag: str
    lexicon_content_hash: str
    config_hash: str
    cache_fingerprint: str
    cache_hit: bool
    invalidation_reason: str = ""
    extra_flags: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "normalized_query": self.normalized_query,
            "canonical_series": self.canonical_series,
            "expanded_tokens": list(self.expanded_tokens),
            "steps": [step.to_dict() for step in self.steps],
            "lexicon_version_tag": self.lexicon_version_tag,
            "lexicon_content_hash": self.lexicon_content_hash,
            "config_hash": self.config_hash,
            "cache_fingerprint": self.cache_fingerprint,
            "cache_hit": self.cache_hit,
            "invalidation_reason": self.invalidation_reason,
            "extra_flags": list(self.extra_flags),
        }
