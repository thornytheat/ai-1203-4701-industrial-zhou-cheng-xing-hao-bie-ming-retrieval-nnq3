"""Tests for M8 whole-inquiry-sheet allocation: gate-only eligibility, concurrency, withdrawals, swaps."""

from __future__ import annotations

import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path

from bearing_alias_search.inquiry_allocation.contracts import (
    REASON_CROSS_LINE_SWAP,
    REASON_FIRST_PLAN,
    REASON_REQUEST_CHANGED,
    REASON_WITHDRAWAL,
    StaleAllocationRevisionError,
    STATE_CONFIRMED,
    STATE_PENDING,
    STATE_SHORTAGE,
)
from bearing_alias_search.pipeline import BearingSearchPipeline


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = PROJECT_ROOT / "configs"
SAMPLE_DIR = PROJECT_ROOT / "sample_data"

KILN_LINE = {
    "line_id": "L1",
    "raw_query": "NU208E-TVP2-C3 高温窑炉",
    "scene": "high_temp_kiln",
    "required_bore_mm": 40.0,
    "required_dynamic_kn": 54.0,
    "quantity": 1,
}
SPINDLE_LINE = {
    "line_id": "L2",
    "raw_query": "36110P4 主轴精磨",
    "scene": "spindle_precision",
    "required_bore_mm": 50.0,
    "required_dynamic_kn": 26.0,
    "quantity": 1,
}
GENERAL_6205 = {
    "scene": "general_motor",
    "required_bore_mm": 25.0,
    "required_dynamic_kn": 14.0,
}


class TestInquiryAllocation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.db_path = root / "allocation.sqlite3"
        self.audit_dir = root / "audit"
        self.pipeline = BearingSearchPipeline(self.db_path, CONFIG_DIR, self.audit_dir)
        self.pipeline.seed_from_directory(SAMPLE_DIR)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _stock(self, *rows: tuple[str, int]) -> None:
        catalog = {item["sku_id"]: item["canonical_code"] for item in
                   json.loads((SAMPLE_DIR / "bearing_catalog.json").read_text(encoding="utf-8"))}
        payload = [
            {"sku_id": sku_id, "canonical_code": catalog[sku_id], "on_hand_qty": qty}
            for sku_id, qty in rows
        ]
        self.pipeline.sync_inventory(payload)

    def _by_line(self, plan) -> dict:
        return {line.line_id: line for line in plan.lines}

    # ------------------------------------------------------------ eligibility
    def test_blocked_bearings_never_allocated_even_to_pad_sheet(self) -> None:
        """The kiln-banned polyamide ECP bearing must never fill the kiln line."""
        # Only the banned ECP is stocked; the approved EM is absent from inventory entirely.
        self._stock(("BRG-NU208-ECP-C3", 9))
        plan = self.pipeline.allocate_sheet("S1", [KILN_LINE])
        line = self._by_line(plan)["L1"]
        self.assertEqual(line.state, STATE_SHORTAGE)
        self.assertEqual(line.shortage_reason, "NO_GATE_APPROVED_SKU_WITH_FREE_STOCK")
        blocked = {b.canonical_code for b in line.blocked_candidates}
        self.assertIn("NU208ECP/C3", blocked)
        # The banned SKU retains its full stock; nothing was reserved against it.
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-NU208-ECP-C3").reserved_qty, 0)

    def test_approved_sku_with_zero_stock_reports_insufficient_free_stock(self) -> None:
        """An approved SKU that exists but has no free stock yields a distinct shortage reason."""
        self._stock(("BRG-NU208-EM-C3", 0), ("BRG-NU208-ECP-C3", 9))
        plan = self.pipeline.allocate_sheet("S1Z", [KILN_LINE])
        line = self._by_line(plan)["L1"]
        self.assertEqual(line.state, STATE_SHORTAGE)
        self.assertEqual(line.shortage_reason, "INSUFFICIENT_FREE_STOCK_ACROSS_APPROVED_SKUS")
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-NU208-EM-C3").reserved_qty, 0)

    def test_dimension_mismatched_approved_sku_rejected_for_auto_assignment(self) -> None:
        """A gate-approved but wrong-bore SKU (term-overlap noise) cannot be auto-assigned."""
        self._stock(("BRG-NU208-EM-C3", 0), ("BRG-22212-E-C3", 9), ("BRG-22212-E-K-C3", 9))
        plan = self.pipeline.allocate_sheet("S1B", [KILN_LINE])
        line = self._by_line(plan)["L1"]
        self.assertEqual(line.state, STATE_SHORTAGE)
        rejected = {b.canonical_code: b.block_source for b in line.blocked_candidates}
        self.assertEqual(rejected.get("22212E/C3"), "DIMENSION_FIT_REJECTED")

    def test_happy_plan_reserves_gate_approved_skus_for_every_line(self) -> None:
        self._stock(
            ("BRG-NU208-EM-C3", 3), ("BRG-7010C-P4", 2),
            ("BRG-6205-2RS1-C3", 6), ("BRG-22212-E-C3", 4),
        )
        lines = [
            KILN_LINE, SPINDLE_LINE,
            {"line_id": "L3", "raw_query": "６２０５－２ＲＳＲ／Ｃ３ ⚙️", **GENERAL_6205, "quantity": 3},
            {"line_id": "L4", "raw_query": "53512/C3", "scene": "general_motor",
             "required_bore_mm": 60.0, "required_dynamic_kn": 150.0, "quantity": 2},
        ]
        plan = self.pipeline.allocate_sheet("S2", lines)
        self.assertEqual(plan.shortage_lines, ())
        self.assertEqual(plan.sheet_status, "PENDING")
        chosen = {line.line_id: line.canonical_code for line in plan.lines}
        self.assertEqual(chosen["L1"], "NU208EM/C3")
        self.assertEqual(chosen["L2"], "7010C/P4")
        self.assertEqual(chosen["L4"], "22212E/C3")
        # Reservations match requested quantities.
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-NU208-EM-C3").reserved_qty, 1)
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-6205-2RS1-C3").reserved_qty, 3)
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-22212-E-C3").reserved_qty, 2)
        for line in plan.lines:
            self.assertEqual(line.recompute_reason, REASON_FIRST_PLAN)

    # ------------------------------------------------------------ concurrency
    def test_concurrent_identical_retries_do_not_double_reserve(self) -> None:
        self._stock(("BRG-NU208-EM-C3", 1))
        plans: list = []
        errors: list[Exception] = []

        def worker() -> None:
            try:
                plans.append(self.pipeline.allocate_sheet("CONC", copy.deepcopy([KILN_LINE])))
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual({p.revision for p in plans}, {1})
        self.assertEqual(sum(1 for p in plans if p.idempotent_replay), 7)
        # A single unit exists; concurrent retries must never reserve it twice.
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-NU208-EM-C3").reserved_qty, 1)

    # ------------------------------------------------------------ withdrawal
    def test_withdrawal_invalidates_only_affected_pending_line_and_preserves_others(self) -> None:
        self._stock(("BRG-NU208-EM-C3", 1), ("BRG-7010C-P4", 2))
        self.pipeline.allocate_sheet("WD", [KILN_LINE, SPINDLE_LINE])
        receipt = self.pipeline.register_supplier_withdrawal(
            "W-1", "BRG-NU208-EM-C3", 1, "supplier cancelled lot", sheet_id="WD"
        )
        self.assertEqual(receipt.invalidated_lines, ("L1",))
        plan = receipt.plan
        self.assertIsNotNone(plan)
        self.assertEqual(plan.recomputed_lines, ("L1",))
        lines = self._by_line(plan)
        self.assertEqual(lines["L1"].state, STATE_SHORTAGE)
        self.assertEqual(lines["L1"].recompute_reason, REASON_WITHDRAWAL)
        # The spindle line is untouched and keeps its reservation.
        self.assertEqual(lines["L2"].state, STATE_PENDING)
        self.assertEqual(lines["L2"].canonical_code, "7010C/P4")
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-7010C-P4").reserved_qty, 1)
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-NU208-EM-C3").on_hand_qty, 0)

    def test_withdrawal_event_is_idempotent(self) -> None:
        self._stock(("BRG-NU208-EM-C3", 3))
        self.pipeline.allocate_sheet("WDI", [KILN_LINE])
        first = self.pipeline.register_supplier_withdrawal(
            "W-9", "BRG-NU208-EM-C3", 1, "first", sheet_id="WDI"
        )
        second = self.pipeline.register_supplier_withdrawal(
            "W-9", "BRG-NU208-EM-C3", 1, "duplicate", sheet_id="WDI", recompute=False
        )
        self.assertFalse(first.idempotent_replay)
        self.assertTrue(second.idempotent_replay)
        # On-hand was deducted exactly once.
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-NU208-EM-C3").on_hand_qty, 2)
        self.assertEqual(len(self.pipeline.allocator.list_withdrawals()), 1)

    def test_rejected_swap_escalation_preserves_other_pending_reservation(self) -> None:
        """When no swap can rescue the short line, frozen pending lines keep their stock."""
        self._stock(("BRG-6205-2RS1-C3", 1), ("BRG-6205-2Z-C3-HT", 5))
        lines = [
            {"line_id": "L1", "raw_query": "6205-2RSR/C3", **GENERAL_6205, "quantity": 1},
            {"line_id": "L2", "raw_query": "6205-ZZ/C3", **GENERAL_6205, "quantity": 1},
        ]
        self.pipeline.allocate_sheet("RSE", lines)
        # Withdraw all 2Z: L2 (a 2Z query) loses its only fitting SKU; L1 keeps the scarce 2RS1.
        receipt = self.pipeline.register_supplier_withdrawal(
            "W-Z", "BRG-6205-2Z-C3-HT", 5, "shield recall", sheet_id="RSE"
        )
        plan = receipt.plan
        result = self._by_line(plan)
        self.assertEqual(result["L1"].state, STATE_PENDING)
        self.assertEqual(result["L1"].canonical_code, "6205-2RS1/C3")
        self.assertEqual(result["L2"].state, STATE_SHORTAGE)
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-6205-2RS1-C3").reserved_qty, 1)
        # L1 still confirms cleanly despite L2's shortage.
        confirmed = self.pipeline.confirm_allocation("RSE")
        self.assertEqual(self._by_line(confirmed)["L1"].state, STATE_CONFIRMED)

    # ------------------------------------------------------------ swap
    def test_global_swap_frees_held_sku_to_rescue_otherwise_short_line(self) -> None:
        self._stock(("BRG-NU208-EM-C3", 1), ("BRG-NU208-ECP-C3", 5))
        general = {"scene": "general_motor", "required_bore_mm": 40.0, "required_dynamic_kn": 54.0}
        initial = [
            {"line_id": "L1", "raw_query": "NU208E-M-C3", **general, "quantity": 1},
            {"line_id": "L2", "raw_query": "NU208E-TVP2-C3", **general, "quantity": 1},
        ]
        self.pipeline.allocate_sheet("SWP", initial)
        # L2 becomes a kiln line whose ONLY eligible SKU is the single EM, currently held by L1.
        changed = [
            {"line_id": "L1", "raw_query": "NU208E-M-C3", **general, "quantity": 1},
            {"line_id": "L2", "raw_query": "NU208E-TVP2-C3 高温窑炉", "scene": "high_temp_kiln",
             "required_bore_mm": 40.0, "required_dynamic_kn": 54.0, "quantity": 1},
        ]
        plan = self.pipeline.allocate_sheet("SWP", changed)
        self.assertEqual(plan.shortage_lines, ())
        result = self._by_line(plan)
        self.assertEqual(result["L2"].canonical_code, "NU208EM/C3")
        self.assertEqual(result["L1"].canonical_code, "NU208ECP/C3")
        self.assertTrue(result["L1"].displaced)
        self.assertEqual(result["L1"].recompute_reason, REASON_CROSS_LINE_SWAP)
        self.assertEqual(result["L2"].recompute_reason, REASON_REQUEST_CHANGED)
        # Each SKU reserved exactly once.
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-NU208-EM-C3").reserved_qty, 1)
        self.assertEqual(self.pipeline.allocator.get_inventory("BRG-NU208-ECP-C3").reserved_qty, 1)

    def test_minimal_change_recompute_only_touches_changed_line(self) -> None:
        self._stock(("BRG-6205-2RS1-C3", 6), ("BRG-6205-2Z-C3-HT", 5))
        lines = [
            {"line_id": "L1", "raw_query": "6205-2RSR/C3", **GENERAL_6205, "quantity": 1},
            {"line_id": "L2", "raw_query": "6205-ZZ/C3", **GENERAL_6205, "quantity": 1},
        ]
        self.pipeline.allocate_sheet("MC", lines)
        changed = copy.deepcopy(lines)
        changed[1]["quantity"] = 2
        plan = self.pipeline.allocate_sheet("MC", changed)
        self.assertEqual(plan.recomputed_lines, ("L2",))
        result = self._by_line(plan)
        self.assertEqual(result["L1"].recompute_reason, "")
        self.assertEqual(result["L2"].recompute_reason, REASON_REQUEST_CHANGED)

    # ------------------------------------------------------------ confirmation
    def test_confirm_deducts_stock_and_rejects_stale_revision(self) -> None:
        self._stock(("BRG-7010C-P4", 2))
        self.pipeline.allocate_sheet("CFM", [SPINDLE_LINE])
        # Drive a second revision by changing the requested quantity (on_hand=2 covers it).
        changed = copy.deepcopy(SPINDLE_LINE)
        changed["quantity"] = 2
        self.pipeline.allocate_sheet("CFM", [changed])
        confirmed = self.pipeline.confirm_allocation("CFM")
        self.assertEqual(confirmed.revision, 2)
        self.assertEqual(confirmed.sheet_status, "CONFIRMED")
        sku = self.pipeline.allocator.get_inventory("BRG-7010C-P4")
        self.assertEqual(sku.on_hand_qty, 0)
        self.assertEqual(sku.reserved_qty, 0)
        # Replaying confirmation is idempotent.
        again = self.pipeline.confirm_allocation("CFM")
        self.assertTrue(again.idempotent_replay)
        # A stale revision cannot confirm a newer plan.
        with self.assertRaises(StaleAllocationRevisionError):
            self.pipeline.confirm_allocation("CFM", expected_revision=1)

    def test_full_rebuild_recomputes_every_line(self) -> None:
        self._stock(("BRG-6205-2RS1-C3", 6), ("BRG-7010C-P4", 2))
        lines = [
            {"line_id": "L1", "raw_query": "6205-2RSR/C3", **GENERAL_6205, "quantity": 1},
            {"line_id": "L2", "raw_query": "36110P4 主轴精磨", "scene": "spindle_precision",
             "required_bore_mm": 50.0, "required_dynamic_kn": 26.0, "quantity": 1},
        ]
        self.pipeline.allocate_sheet("FRB", lines)
        rebuilt = self.pipeline.allocate_sheet("FRB", lines, full_rebuild=True)
        self.assertEqual(rebuilt.revision, 2)
        self.assertTrue(all(line.recompute_reason == "FULL_REBUILD" for line in rebuilt.lines))


if __name__ == "__main__":
    unittest.main()
