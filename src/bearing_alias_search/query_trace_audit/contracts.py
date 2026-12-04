"""Data contracts for version-bound query audit records and atomic snapshot exports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class QueryTraceRecord:
    trace_id: str
    raw_query: str
    normalized_query: str
    scene: str
    lexicon_version: str
    lexicon_hash: str
    config_hash: str
    status_code: str
    approved_skus: tuple[str, ...]
    blocked_skus: tuple[str, ...]
    rewrite_steps: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    offset_spans: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "raw_query": self.raw_query,
            "normalized_query": self.normalized_query,
            "scene": self.scene,
            "lexicon_version": self.lexicon_version,
            "lexicon_hash": self.lexicon_hash,
            "config_hash": self.config_hash,
            "status_code": self.status_code,
            "approved_skus": list(self.approved_skus),
            "blocked_skus": list(self.blocked_skus),
            "rewrite_steps": list(self.rewrite_steps),
            "offset_spans": list(self.offset_spans),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class TraceExportReceipt:
    snapshot_path: str
    record_count: int
    checksum: str
    exported_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_path": self.snapshot_path,
            "record_count": self.record_count,
            "checksum": self.checksum,
            "exported_at": self.exported_at,
        }


@dataclass(frozen=True)
class AuditSnapshotManifest:
    active_lexicon_version: str
    active_lexicon_hash: str
    config_hash: str
    total_traces: int
    blocked_total: int
    empty_total: int
    traces: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_lexicon_version": self.active_lexicon_version,
            "active_lexicon_hash": self.active_lexicon_hash,
            "config_hash": self.config_hash,
            "total_traces": self.total_traces,
            "blocked_total": self.blocked_total,
            "empty_total": self.empty_total,
            "traces": list(self.traces),
        }
