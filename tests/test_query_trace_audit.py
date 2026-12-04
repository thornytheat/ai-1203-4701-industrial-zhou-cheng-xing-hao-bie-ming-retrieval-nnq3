"""Unit tests for query_trace_audit persistence and atomic JSON snapshot exports."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bearing_alias_search.banned_swap_gate.contracts import (
    BlockedCandidateNotice,
    GateEvaluationResult,
)
from bearing_alias_search.catalog_db import BearingCatalogDB
from bearing_alias_search.query_trace_audit.service import QueryTraceAuditService
from bearing_alias_search.suffix_rewriter.contracts import RewriteExpansion, RewriteStep


class TestQueryTraceAudit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "audit.sqlite3"
        self.snap_dir = Path(self._tmp.name) / "snapshots"
        self.db = BearingCatalogDB(self.db_path)
        self.audit = QueryTraceAuditService(self.db, self.snap_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _sample_expansion(self, version_tag: str = "lex-2026.01", lex_hash: str = "hash-a") -> RewriteExpansion:
        return RewriteExpansion(
            raw_query="６２０５－２ＲＳＲ／Ｃ３",
            normalized_query="6205 2RSR C3",
            canonical_series="6205",
            expanded_tokens=("6205", "2RSR", "2RS1", "C3"),
            steps=(RewriteStep("2RSR", "2RS1", "DIN", "seal", 1),),
            lexicon_version_tag=version_tag,
            lexicon_content_hash=lex_hash,
            config_hash="cfg-1",
            cache_fingerprint="fp-1",
            cache_hit=False,
        )

    def test_record_and_fetch_trace_binds_lexicon_and_config_hashes(self) -> None:
        gate = GateEvaluationResult(
            scene="high_temp_kiln",
            approved=(),
            blocked=(BlockedCandidateNotice("BRG-1", "6205-2RS1/C3", "high_temp_kiln", "SCENE_POLICY", "seal banned"),),
            active_conflict_count=0,
        )
        rec = self.audit.record_trace(self._sample_expansion(), gate, "OK", [{"start": 0, "end": 4}])
        fetched = self.audit.get_trace(rec.trace_id)
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched["lexicon_version"], "lex-2026.01")
        self.assertEqual(fetched["lexicon_hash"], "hash-a")
        self.assertEqual(fetched["config_hash"], "cfg-1")
        self.assertEqual(fetched["blocked_skus"], ["BRG-1"])

    def test_traces_persist_across_fresh_database_connection(self) -> None:
        gate = GateEvaluationResult(scene="general_motor", approved=(), blocked=(), active_conflict_count=0)
        rec = self.audit.record_trace(self._sample_expansion(), gate, "OK", [])
        reopened = QueryTraceAuditService(BearingCatalogDB(self.db_path), self.snap_dir)
        self.assertIsNotNone(reopened.get_trace(rec.trace_id))

    def test_filter_traces_by_lexicon_version(self) -> None:
        gate = GateEvaluationResult(scene="general_motor", approved=(), blocked=(), active_conflict_count=0)
        self.audit.record_trace(self._sample_expansion("lex-2026.01", "h1"), gate, "OK", [])
        self.audit.record_trace(self._sample_expansion("lex-2026.07", "h2"), gate, "OK", [])
        v1_list = self.audit.list_traces(lexicon_version="lex-2026.01")
        v2_list = self.audit.list_traces(lexicon_version="lex-2026.07")
        self.assertEqual(len(v1_list), 1)
        self.assertEqual(len(v2_list), 1)

    def test_atomic_json_snapshot_export_and_checksum_validation(self) -> None:
        gate = GateEvaluationResult(scene="general_motor", approved=(), blocked=(), active_conflict_count=0)
        self.audit.record_trace(self._sample_expansion(), gate, "EMPTY_MATCH_SET", [])
        receipt = self.audit.export_atomic_snapshot("lex-2026.01", "hash-a", "cfg-1")
        self.assertEqual(receipt.record_count, 1)
        loaded = self.audit.read_snapshot()
        self.assertTrue(loaded["checksum_valid"])
        self.assertEqual(loaded["manifest"]["empty_total"], 1)

    def test_missing_trace_returns_none(self) -> None:
        self.assertIsNone(self.audit.get_trace("TRC-NONEXISTENT"))

    def test_snapshot_leaves_no_temp_files_in_directory(self) -> None:
        self.audit.export_atomic_snapshot("lex-2026.01", "hash-a", "cfg-1")
        tmp_files = [p.name for p in self.snap_dir.iterdir() if p.name.startswith(".tmp_")]
        self.assertEqual(tmp_files, [])
