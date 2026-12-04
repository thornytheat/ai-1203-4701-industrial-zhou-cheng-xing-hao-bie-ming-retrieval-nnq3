"""Unit tests for banned_swap_gate including TRAP-14 duplicate-key conflict attribution."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bearing_alias_search.banned_swap_gate.contracts import BannedSwapRule
from bearing_alias_search.banned_swap_gate.service import BannedSwapGateService
from bearing_alias_search.bearing_inverted.contracts import BearingSkuRecord
from bearing_alias_search.catalog_db import BearingCatalogDB
from bearing_alias_search.load_compat_scorer.contracts import (
    ChannelScoreBreakdown,
    ScoredBearingCandidate,
)


CONFIG_MATRIX = Path(__file__).resolve().parents[1] / "configs" / "standards_matrix.json"


def _candidate(code: str, seal: str, cage: str, max_temp: int, precision: str, clearance: str) -> ScoredBearingCandidate:
    sku = BearingSkuRecord(
        sku_id=f"SKU-{code}",
        canonical_code=code,
        base_series=code.split("/")[0],
        standard="ISO",
        brand="TEST",
        bearing_type="cylindrical_roller",
        bore_mm=40.0,
        outer_mm=80.0,
        width_mm=18.0,
        dynamic_load_kn=55.0,
        static_load_kn=53.0,
        max_temp_c=max_temp,
        precision_grade=precision,
        seal=seal,
        clearance=clearance,
        cage=cage,
        aliases=(),
        hist_avg_position=2,
        hist_clicks=100,
    )
    breakdown = ChannelScoreBreakdown(1, 1, 1, 1.0, 1.0, 1.0, 1.0, 1.0, 0.6, 1.5)
    return ScoredBearingCandidate(sku=sku, fused_score=0.95, debiased_score=1.0, breakdown=breakdown, matched_terms=())


class TestBannedSwapGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BearingCatalogDB(Path(self._tmp.name) / "gate.sqlite3")
        matrix = json.loads(CONFIG_MATRIX.read_text(encoding="utf-8"))
        self.gate = BannedSwapGateService(self.db, matrix)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap14_duplicate_key_value_conflict_recorded_and_exported(self) -> None:
        """TRAP-14: Duplicate business-key rules with conflicting values must not silently overwrite; conflicts must be persisted and exportable."""
        rules = [
            BannedSwapRule("NU208EM/C3", "NU208ECP/C3", "high_temp_kiln", "ALLOW", 150, "GB", "Local temp waiver"),
            BannedSwapRule("NU208EM/C3", "NU208ECP/C3", "high_temp_kiln", "BLOCK", 120, "ISO", "ISO thermal limit"),
        ]
        report = self.gate.import_rules(rules)
        self.assertEqual(report.conflict_count, 1)
        self.assertEqual(report.conflicts[0].kept_decision, "BLOCK")
        self.assertEqual(report.conflicts[0].kept_standard, "ISO")
        self.assertEqual(report.conflicts[0].dropped_decision, "ALLOW")
        self.assertIn("stricter block decision", report.conflicts[0].resolution_reason)

        export_file = Path(self._tmp.name) / "conflicts.json"
        self.gate.export_conflicts_json(export_file)
        exported = json.loads(export_file.read_text(encoding="utf-8"))
        self.assertEqual(exported["conflict_count"], 1)
        self.assertEqual(exported["conflicts"][0]["kept_standard"], "ISO")

    def test_trap14_reverse_order_import_keeps_identical_stricter_rule(self) -> None:
        rules = [
            BannedSwapRule("NU208EM/C3", "NU208ECP/C3", "high_temp_kiln", "BLOCK", 120, "ISO", "ISO thermal limit"),
            BannedSwapRule("NU208EM/C3", "NU208ECP/C3", "high_temp_kiln", "ALLOW", 150, "GB", "Local temp waiver"),
        ]
        report = self.gate.import_rules(rules)
        self.assertEqual(report.conflict_count, 1)
        self.assertEqual(report.conflicts[0].kept_decision, "BLOCK")

    def test_high_temp_kiln_blocks_polyamide_cage_and_rubber_seal(self) -> None:
        ecp = _candidate("NU208ECP/C3", "OPEN", "ECP", 120, "P6", "C3")
        em = _candidate("NU208EM/C3", "OPEN", "EM", 200, "P6", "C3")
        res = self.gate.evaluate_candidates([ecp, em], scene="high_temp_kiln")
        self.assertEqual([c.sku.canonical_code for c in res.approved], ["NU208EM/C3"])
        self.assertEqual([b.canonical_code for b in res.blocked], ["NU208ECP/C3"])

    def test_spindle_precision_blocks_low_precision_and_c4_clearance(self) -> None:
        p0 = _candidate("7010C/P0", "OPEN", "J", 120, "P0", "C4")
        p4 = _candidate("7010C/P4", "OPEN", "M", 140, "P4", "CN")
        res = self.gate.evaluate_candidates([p0, p4], scene="spindle_precision")
        self.assertEqual([c.sku.canonical_code for c in res.approved], ["7010C/P4"])
        self.assertEqual(len(res.blocked), 1)

    def test_explicit_tapered_bore_swap_ban_blocks_candidate(self) -> None:
        self.gate.import_rules(
            [BannedSwapRule("22212E/C3", "22212EK/C3", "general_motor", "BLOCK", 200, "ISO", "Tapered bore mismatch")]
        )
        cyl = _candidate("22212E/C3", "OPEN", "E", 200, "P0", "C3")
        tap = _candidate("22212EK/C3", "OPEN", "E", 200, "P0", "C3")
        res = self.gate.evaluate_candidates([cyl, tap], scene="general_motor", source_hint="22212")
        self.assertEqual([c.sku.canonical_code for c in res.approved], ["22212E/C3"])
        self.assertEqual(res.blocked[0].block_source, "EXPLICIT_RULE:22212E/C3=>22212EK/C3@general_motor")

    def test_identical_duplicate_rule_does_not_create_false_conflict(self) -> None:
        rule = BannedSwapRule("A", "B", "general_motor", "BLOCK", 120, "ISO", "Same rule")
        report = self.gate.import_rules([rule, rule])
        self.assertEqual(report.conflict_count, 0)
