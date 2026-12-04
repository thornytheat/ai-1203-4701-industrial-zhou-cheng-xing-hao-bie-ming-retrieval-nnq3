"""Audit ledger service binding bearing retrieval outputs to lexicon/config fingerprints and atomic snapshots."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bearing_alias_search.banned_swap_gate.contracts import GateEvaluationResult
from bearing_alias_search.catalog_db import BearingCatalogDB, atomic_write_json, stable_digest
from bearing_alias_search.query_trace_audit.contracts import (
    AuditSnapshotManifest,
    QueryTraceRecord,
    TraceExportReceipt,
)
from bearing_alias_search.suffix_rewriter.contracts import RewriteExpansion


class QueryTraceAuditService:
    """Persists query execution audit records in SQLite WAL and exports atomic JSON snapshots."""

    def __init__(self, db: BearingCatalogDB, snapshot_dir: str | Path) -> None:
        self._db = db
        self._snapshot_dir = Path(snapshot_dir)
        self._snapshot_dir.mkdir(parents=True, exist_ok=True)

    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _generate_trace_id(
        self,
        raw_query: str,
        lexicon_hash: str,
        config_hash: str,
        timestamp: str,
    ) -> str:
        seed = stable_digest(
            {
                "raw_query": raw_query,
                "lexicon_hash": lexicon_hash,
                "config_hash": config_hash,
                "timestamp": timestamp,
            }
        )
        return f"TRC-{seed[:14].upper()}"

    def record_trace(
        self,
        expansion: RewriteExpansion,
        gate_result: GateEvaluationResult,
        status_code: str,
        offset_spans: list[dict[str, Any]],
    ) -> QueryTraceRecord:
        """Record a complete retrieval trace tied to the active lexicon hash and config hash."""
        now_iso = self._now_iso()
        trace_id = self._generate_trace_id(
            expansion.raw_query,
            expansion.lexicon_content_hash,
            expansion.config_hash,
            now_iso,
        )
        approved_skus = tuple(cand.sku.sku_id for cand in gate_result.approved)
        blocked_skus = tuple(notice.sku_id for notice in gate_result.blocked)
        rewrite_steps = tuple(step.to_dict() for step in expansion.steps)
        record = QueryTraceRecord(
            trace_id=trace_id,
            raw_query=expansion.raw_query,
            normalized_query=expansion.normalized_query,
            scene=gate_result.scene,
            lexicon_version=expansion.lexicon_version_tag,
            lexicon_hash=expansion.lexicon_content_hash,
            config_hash=expansion.config_hash,
            status_code=status_code,
            approved_skus=approved_skus,
            blocked_skus=blocked_skus,
            rewrite_steps=rewrite_steps,
            offset_spans=tuple(offset_spans),
            created_at=now_iso,
        )
        payload_json = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True)
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO query_trace_records (
                    trace_id, raw_query, normalized_query, scene, lexicon_version,
                    lexicon_hash, config_hash, status_code, candidate_count,
                    blocked_count, trace_payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.trace_id,
                    record.raw_query,
                    record.normalized_query,
                    record.scene,
                    record.lexicon_version,
                    record.lexicon_hash,
                    record.config_hash,
                    record.status_code,
                    len(approved_skus),
                    len(blocked_skus),
                    payload_json,
                    now_iso,
                ),
            )
        return record

    def list_traces(self, limit: int = 50, lexicon_version: str = "") -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            if lexicon_version:
                rows = conn.execute(
                    """
                    SELECT trace_payload_json FROM query_trace_records
                    WHERE lexicon_version = ?
                    ORDER BY created_at DESC, trace_id DESC
                    LIMIT ?
                    """,
                    (lexicon_version, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT trace_payload_json FROM query_trace_records
                    ORDER BY created_at DESC, trace_id DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
        return [json.loads(row["trace_payload_json"]) for row in rows]

    def get_trace(self, trace_id: str) -> dict[str, Any] | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT trace_payload_json FROM query_trace_records WHERE trace_id = ?",
                (trace_id,),
            ).fetchone()
        return json.loads(row["trace_payload_json"]) if row else None

    def build_manifest(
        self,
        active_lexicon_version: str,
        active_lexicon_hash: str,
        config_hash: str,
    ) -> AuditSnapshotManifest:
        traces = self.list_traces(limit=500)
        blocked_total = sum(len(item.get("blocked_skus", [])) for item in traces)
        empty_total = sum(1 for item in traces if item.get("status_code") == "EMPTY_MATCH_SET")
        return AuditSnapshotManifest(
            active_lexicon_version=active_lexicon_version,
            active_lexicon_hash=active_lexicon_hash,
            config_hash=config_hash,
            total_traces=len(traces),
            blocked_total=blocked_total,
            empty_total=empty_total,
            traces=tuple(traces),
        )

    def export_atomic_snapshot(
        self,
        active_lexicon_version: str,
        active_lexicon_hash: str,
        config_hash: str,
        filename: str = "query_trace_snapshot.json",
    ) -> TraceExportReceipt:
        manifest = self.build_manifest(active_lexicon_version, active_lexicon_hash, config_hash)
        payload = manifest.to_dict()
        checksum = stable_digest(payload)
        exported_at = self._now_iso()
        envelope = {
            "checksum": checksum,
            "exported_at": exported_at,
            "manifest": payload,
        }
        out_path = self._snapshot_dir / filename
        atomic_write_json(out_path, envelope)
        return TraceExportReceipt(
            snapshot_path=str(out_path),
            record_count=manifest.total_traces,
            checksum=checksum,
            exported_at=exported_at,
        )

    def read_snapshot(self, filename: str = "query_trace_snapshot.json") -> dict[str, Any]:
        path = self._snapshot_dir / filename
        data = json.loads(path.read_text(encoding="utf-8"))
        expected = data.get("checksum", "")
        actual = stable_digest(data.get("manifest", {}))
        data["checksum_valid"] = bool(expected and expected == actual)
        return data
