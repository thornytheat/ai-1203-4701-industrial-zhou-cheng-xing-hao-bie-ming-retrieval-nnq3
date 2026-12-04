"""Whole-inquiry-sheet allocation service.

Builds confirmable per-sheet allocation plans on top of the existing retrieval +
banned-swap gate pipeline. Only gate-approved recommendations are ever eligible to
fill an order line; blocked bearings can never be used to pad a short sheet.

Concurrency model
-----------------
Plan computation and confirmation run inside ``BEGIN IMMEDIATE`` transactions
(see :meth:`BearingCatalogDB.immediate_transaction`). The single SQLite WAL writer
therefore serializes concurrent retries for the same inquiry sheet, and tentative
reservations are adjusted inside the same transaction that writes the plan, so the
same SKU stock can never be occupied twice by a concurrent retry.

Recompute model
---------------
Supplier withdrawals invalidate only the pending allocations referencing the
withdrawn SKU. Other pending lines keep their reservations (minimal edit set). The
backtracking solver first tries to satisfy the invalidated lines without touching
them, and only escalates to a cross-line swap (freeing a SKU held by another
pending line) when a shortage cannot otherwise be avoided.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable

from bearing_alias_search.catalog_db import BearingCatalogDB, stable_digest
from bearing_alias_search.inquiry_allocation.contracts import (
    AllocationCandidate,
    AllocationPlan,
    InquiryLineSpec,
    InventorySku,
    LineAllocation,
    LineBlockedNotice,
    REASON_CROSS_LINE_SWAP,
    REASON_FIRST_PLAN,
    REASON_FULL_REBUILD,
    REASON_IDEMPOTENT_REPLAY,
    REASON_REQUEST_CHANGED,
    REASON_WITHDRAWAL,
    SHEET_CONFIRMED,
    SHEET_PARTIAL,
    SHEET_PENDING,
    SHEET_SHORTAGE,
    StaleAllocationRevisionError,
    STATE_CONFIRMED,
    STATE_INVALIDATED,
    STATE_PENDING,
    STATE_SHORTAGE,
    SupplierWithdrawal,
    WithdrawalReceipt,
)


# A search callback runs the full lex -> rewrite -> retrieve -> score -> gate pipeline
# for one inquiry line and returns the pipeline's search_query() response dict.
SearchCallback = Callable[[InquiryLineSpec], dict[str, Any]]


class InquiryAllocationService:
    """Allocates gate-approved bearing SKUs across all lines of an inquiry sheet."""

    # Recompute-reason taxonomy surfaced to callers (mirrors inquiry_allocation.contracts).
    REPLAY_REASON = REASON_IDEMPOTENT_REPLAY

    def __init__(self, db: BearingCatalogDB, bore_tol_mm: float = 0.05) -> None:
        self._db = db
        self._bore_tol = float(bore_tol_mm)

    # ------------------------------------------------------------------ utils
    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _spec_digest(self, line: InquiryLineSpec) -> str:
        return stable_digest(
            {
                "raw_query": line.raw_query,
                "scene": line.scene,
                "required_bore_mm": line.required_bore_mm,
                "required_dynamic_kn": line.required_dynamic_kn,
                "quantity": line.quantity,
                "top_k": line.top_k,
            }
        )

    def _request_fingerprint(self, sheet_id: str, lines: list[InquiryLineSpec]) -> str:
        return stable_digest(
            {
                "sheet_id": sheet_id,
                "lines": [
                    {
                        "line_id": line.line_id,
                        "digest": self._spec_digest(line),
                    }
                    for line in sorted(lines, key=lambda item: item.line_id)
                ],
            }
        )

    # -------------------------------------------------------------- inventory
    def upsert_inventory(
        self,
        sku_id: str,
        canonical_code: str,
        on_hand_qty: int,
    ) -> InventorySku:
        """Register or correct the on-hand stock level for a catalog SKU."""
        if on_hand_qty < 0:
            raise ValueError("on_hand_qty must be non-negative")
        now_iso = self._now_iso()
        with self._db.immediate_transaction() as conn:
            row = conn.execute(
                "SELECT reserved_qty FROM bearing_inventory WHERE sku_id = ?",
                (sku_id,),
            ).fetchone()
            reserved = int(row["reserved_qty"]) if row else 0
            if on_hand_qty < reserved:
                raise ValueError(
                    f"on_hand_qty={on_hand_qty} cannot cover existing reserved_qty={reserved} for {sku_id}"
                )
            conn.execute(
                """
                INSERT INTO bearing_inventory (sku_id, canonical_code, on_hand_qty, reserved_qty, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(sku_id) DO UPDATE SET
                    canonical_code = excluded.canonical_code,
                    on_hand_qty = excluded.on_hand_qty,
                    updated_at = excluded.updated_at
                """,
                (sku_id, canonical_code, int(on_hand_qty), reserved, now_iso),
            )
        return self.get_inventory(sku_id)

    def get_inventory(self, sku_id: str) -> InventorySku:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM bearing_inventory WHERE sku_id = ?",
                (sku_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown inventory SKU: {sku_id}")
        return InventorySku(
            sku_id=row["sku_id"],
            canonical_code=row["canonical_code"],
            on_hand_qty=int(row["on_hand_qty"]),
            reserved_qty=int(row["reserved_qty"]),
        )

    def list_inventory(self) -> list[InventorySku]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM bearing_inventory ORDER BY sku_id ASC"
            ).fetchall()
        return [
            InventorySku(
                sku_id=row["sku_id"],
                canonical_code=row["canonical_code"],
                on_hand_qty=int(row["on_hand_qty"]),
                reserved_qty=int(row["reserved_qty"]),
            )
            for row in rows
        ]

    def _load_inventory_map(self, conn: Any) -> dict[str, InventorySku]:
        rows = conn.execute("SELECT * FROM bearing_inventory").fetchall()
        return {
            row["sku_id"]: InventorySku(
                sku_id=row["sku_id"],
                canonical_code=row["canonical_code"],
                on_hand_qty=int(row["on_hand_qty"]),
                reserved_qty=int(row["reserved_qty"]),
            )
            for row in rows
        }

    def _adjust_reserved(
        self,
        inventory: dict[str, InventorySku],
        sku_id: str,
        delta: int,
    ) -> InventorySku:
        """Pure in-memory reservation change (positive to reserve, negative to release)."""
        sku = inventory[sku_id]
        new_reserved = sku.reserved_qty + delta
        if new_reserved < 0:
            new_reserved = 0
        if new_reserved > sku.on_hand_qty:
            raise ValueError(
                f"Insufficient free stock for {sku_id}: delta={delta}, available={sku.available_qty}"
            )
        updated = InventorySku(
            sku_id=sku.sku_id,
            canonical_code=sku.canonical_code,
            on_hand_qty=sku.on_hand_qty,
            reserved_qty=new_reserved,
        )
        inventory[sku_id] = updated
        return updated

    def _persist_reserved(self, conn: Any, inventory: dict[str, InventorySku], sku_id: str) -> None:
        sku = inventory[sku_id]
        conn.execute(
            "UPDATE bearing_inventory SET reserved_qty = ?, updated_at = ? WHERE sku_id = ?",
            (sku.reserved_qty, self._now_iso(), sku_id),
        )

    def _reserve(self, conn: Any, inventory: dict[str, InventorySku], sku_id: str, qty: int) -> None:
        self._adjust_reserved(inventory, sku_id, qty)
        self._persist_reserved(conn, inventory, sku_id)

    def _release(self, conn: Any, inventory: dict[str, InventorySku], sku_id: str, qty: int) -> None:
        self._adjust_reserved(inventory, sku_id, -qty)
        self._persist_reserved(conn, inventory, sku_id)

    # ----------------------------------------------------------- line helpers
    def _upsert_line(self, conn: Any, sheet_id: str, line: InquiryLineSpec, digest: str) -> None:
        conn.execute(
            """
            INSERT INTO inquiry_lines
                (sheet_id, line_id, raw_query, scene, required_bore_mm, required_dynamic_kn,
                 quantity, top_k, spec_digest, blocked_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '[]')
            ON CONFLICT(sheet_id, line_id) DO UPDATE SET
                raw_query = excluded.raw_query,
                scene = excluded.scene,
                required_bore_mm = excluded.required_bore_mm,
                required_dynamic_kn = excluded.required_dynamic_kn,
                quantity = excluded.quantity,
                top_k = excluded.top_k,
                spec_digest = excluded.spec_digest
            """,
            (
                sheet_id,
                line.line_id,
                line.raw_query,
                line.scene,
                line.required_bore_mm,
                line.required_dynamic_kn,
                int(line.quantity),
                int(line.top_k),
                digest,
            ),
        )

    def _load_lines(self, conn: Any, sheet_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM inquiry_lines WHERE sheet_id = ? ORDER BY line_id ASC",
            (sheet_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def _latest_revision(self, conn: Any, sheet_id: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) AS rev FROM inquiry_allocations WHERE sheet_id = ?",
            (sheet_id,),
        ).fetchone()
        return int(row["rev"])

    def _load_active_allocations(self, conn: Any, sheet_id: str) -> dict[str, dict[str, Any]]:
        revision = self._latest_revision(conn, sheet_id)
        if revision == 0:
            return {}
        rows = conn.execute(
            "SELECT * FROM inquiry_allocations WHERE sheet_id = ? AND revision = ?",
            (sheet_id, revision),
        ).fetchall()
        return {row["line_id"]: dict(row) for row in rows}

    def _withdrawn_sku_ids(self, conn: Any) -> set[str]:
        rows = conn.execute("SELECT DISTINCT sku_id FROM supplier_withdrawals").fetchall()
        return {row["sku_id"] for row in rows}

    # ------------------------------------------------------------- search side
    def _build_candidates(
        self,
        search: SearchCallback,
        line: InquiryLineSpec,
        withdrawn_skus: set[str],
    ) -> tuple[list[AllocationCandidate], tuple[LineBlockedNotice, ...]]:
        """Run the existing search pipeline and keep only gate-approved, fitting, non-withdrawn SKUs.

        Eligibility rules applied on top of the search pipeline:
          * gate-blocked candidates are never eligible (the banned-swap gate already excluded them);
          * withdrawn SKUs are removed from the pool entirely;
          * when the line specifies a required bore, gate-approved SKUs outside the configured
            bore tolerance are rejected as physically non-interchangeable (a different shaft size
            can never be auto-assigned even though the search index returned them on term overlap);
          * same-series SKUs are preferred by the solver; fitting cross-series SKUs are flagged
            ``cross_series`` and only used as a last resort.
        """
        result = search(line)
        blocked = [
            LineBlockedNotice(
                sku_id=str(item.get("sku_id", "")),
                canonical_code=str(item.get("canonical_code", "")),
                block_source=str(item.get("block_source", "")),
                reason=str(item.get("reason", "")),
            )
            for item in result.get("blocked_candidates", [])
        ]
        canonical_series = str(
            result.get("expansion", {}).get("canonical_series", "")
        ).upper()
        candidates: list[AllocationCandidate] = []
        for rank, item in enumerate(result.get("approved_candidates", []), start=1):
            sku_id = str(item["sku_id"])
            if sku_id in withdrawn_skus:
                # A late supplier withdrawal removes the SKU from the eligible pool entirely.
                continue
            base_series = str(item.get("base_series", "")).upper()
            cross_series = bool(canonical_series and base_series and base_series != canonical_series)
            actual_bore = item.get("bore_mm")
            if (
                line.required_bore_mm is not None
                and actual_bore is not None
                and abs(float(actual_bore) - float(line.required_bore_mm)) > self._bore_tol
            ):
                blocked.append(
                    LineBlockedNotice(
                        sku_id=sku_id,
                        canonical_code=str(item["canonical_code"]),
                        block_source="DIMENSION_FIT_REJECTED",
                        reason=(
                            f"Bore {actual_bore}mm outside tolerance {self._bore_tol}mm of required "
                            f"{line.required_bore_mm}mm; not auto-interchangeable"
                        ),
                    )
                )
                continue
            candidates.append(
                AllocationCandidate(
                    sku_id=sku_id,
                    canonical_code=str(item["canonical_code"]),
                    score=float(item.get("debiased_score", item.get("fused_score", 0.0))),
                    rank=rank,
                    base_series=base_series,
                    cross_series=cross_series,
                )
            )
        return candidates, tuple(blocked)

    # ----------------------------------------------------------------- solver
    def _solve(
        self,
        targets: list[str],
        line_records: dict[str, dict[str, Any]],
        candidate_map: dict[str, list[AllocationCandidate]],
        inventory: dict[str, InventorySku],
        current_holdings: dict[str, str],
        frozen_lines: set[str],
    ) -> dict[str, AllocationCandidate | None]:
        """Backtracking assignment of target lines minimizing disruption to existing holdings.

        Two-phase strategy:
          1. Solve using only same-series, gate-approved SKUs (the procurement-safe tier).
          2. Only if that leaves a shortage, re-solve allowing cross-series substitutes,
             which are explicitly flagged on the resulting allocation.

        ``current_holdings`` maps line_id -> sku_id of the prior pending plan.
        ``frozen_lines`` keep their SKU unconditionally; their stock is pre-deducted from
        the available pool. Target lines are tried most-constrained-first and the currently
        held SKU is attempted first so unchanged lines stay untouched and cross-line swaps
        happen only when genuinely needed.
        """
        same_series_map = {
            line_id: [cand for cand in candidate_map.get(line_id, ()) if not cand.cross_series]
            for line_id in targets
        }
        assignment = self._backtrack(
            targets, line_records, same_series_map, inventory, current_holdings, frozen_lines
        )
        if all(assignment.get(line_id) is not None for line_id in targets):
            return assignment
        # Phase 2: cross-series substitutes become the last resort for the still-short lines.
        return self._backtrack(
            targets, line_records, candidate_map, inventory, current_holdings, frozen_lines
        )

    def _global_solve(
        self,
        movable_pending: list[str],
        line_records: dict[str, dict[str, Any]],
        candidate_map: dict[str, list[AllocationCandidate]],
        inventory: dict[str, InventorySku],
        current_holdings: dict[str, str],
        locked_lines: set[str],
    ) -> dict[str, AllocationCandidate | None]:
        """Re-solve every movable pending line globally so a swap can rescue a shortage.

        ``locked_lines`` (confirmed lines and lines outside the sheet) keep their stock and are
        excluded from the search; their reservations are pre-deducted from the available pool.
        Existing holdings are still tried first inside the backtracker, so the global re-solve
        changes as few lines as possible.
        """
        same_series_map = {
            line_id: [cand for cand in candidate_map.get(line_id, ()) if not cand.cross_series]
            for line_id in movable_pending
        }
        assignment = self._backtrack(
            movable_pending, line_records, same_series_map, inventory, current_holdings, locked_lines
        )
        if all(assignment.get(line_id) is not None for line_id in movable_pending):
            return assignment
        return self._backtrack(
            movable_pending, line_records, candidate_map, inventory, current_holdings, locked_lines
        )

    def _backtrack(
        self,
        targets: list[str],
        line_records: dict[str, dict[str, Any]],
        candidate_map: dict[str, list[AllocationCandidate]],
        inventory: dict[str, InventorySku],
        current_holdings: dict[str, str],
        frozen_lines: set[str],
    ) -> dict[str, AllocationCandidate | None]:
        # Most-constrained-first ordering improves backtracking pruning and keeps edits local.
        ordered_targets = sorted(
            targets,
            key=lambda line_id: (
                len(candidate_map.get(line_id, ())),
                line_id,
            ),
        )
        # Working availability. Frozen/locked lines keep their reservations in the inventory
        # layer (callers never release them), so their stock is already excluded from
        # ``available_qty``. Target lines are released before solving, making their prior SKUs
        # reusable. We therefore start directly from each SKU's available quantity and only
        # subtract assignments made during this search.
        availability = {sku_id: sku.available_qty for sku_id, sku in inventory.items()}

        assignment: dict[str, AllocationCandidate | None] = {}

        def candidate_order(line_id: str) -> list[AllocationCandidate]:
            options = list(candidate_map.get(line_id, ()))
            held = current_holdings.get(line_id)

            def sort_key(cand: AllocationCandidate) -> tuple[int, int, float, int, str]:
                return (
                    0 if cand.sku_id == held else 1,  # preserve existing holding first
                    1 if cand.cross_series else 0,     # then prefer same-series substitutes
                    -cand.score,                        # then pipeline recommendation order
                    cand.rank,
                    cand.sku_id,
                )

            options.sort(key=sort_key)
            return options

        def backtrack(index: int) -> bool:
            if index == len(ordered_targets):
                return True
            line_id = ordered_targets[index]
            qty = int(line_records[line_id]["quantity"])
            for cand in candidate_order(line_id):
                if availability.get(cand.sku_id, 0) >= qty:
                    availability[cand.sku_id] -= qty
                    assignment[line_id] = cand
                    if backtrack(index + 1):
                        return True
                    availability[cand.sku_id] += qty
                    assignment.pop(line_id, None)
            assignment[line_id] = None
            return False

        backtrack(0)
        return assignment

    def _shortage_reason(
        self,
        candidates: list[AllocationCandidate],
        inventory: dict[str, InventorySku],
        blocked_notices: tuple[LineBlockedNotice, ...],
    ) -> str:
        """Classify why a line could not be filled from gate-approved, in-stock SKUs."""
        in_stock = [cand for cand in candidates if cand.sku_id in inventory]
        if not in_stock:
            return "NO_GATE_APPROVED_SKU_WITH_FREE_STOCK" if blocked_notices else "EMPTY_MATCH_SET"
        if not any(inventory[cand.sku_id].available_qty > 0 for cand in in_stock):
            return "INSUFFICIENT_FREE_STOCK_ACROSS_APPROVED_SKUS"
        # Candidates with stock exist but none covers the full requested quantity.
        return "INSUFFICIENT_FREE_STOCK_ACROSS_APPROVED_SKUS"

    # ------------------------------------------------------------ plan compute
    def compute_plan(
        self,
        sheet_id: str,
        lines: list[InquiryLineSpec],
        search: SearchCallback,
        full_rebuild: bool = False,
    ) -> AllocationPlan:
        """Compute (or idempotently replay) a confirmable whole-sheet allocation plan.

        Concurrent calls with the same payload are serialized via BEGIN IMMEDIATE; the
        second one observes the first writer's plan and returns it unchanged instead of
        reserving the same stock a second time.
        """
        if not lines:
            raise ValueError("inquiry sheet must contain at least one line")
        line_ids = [line.line_id for line in lines]
        if len(set(line_ids)) != len(line_ids):
            raise ValueError("duplicate line_id values in inquiry sheet")
        for line in lines:
            if line.quantity <= 0:
                raise ValueError(f"line {line.line_id} quantity must be positive")

        fingerprint = self._request_fingerprint(sheet_id, lines)
        now_iso = self._now_iso()

        # Search results depend only on catalog/lexicon state, not on inventory; run the
        # expensive pipeline before taking the write lock to keep the IMMEDIATE transaction short.
        with self._db.transaction() as conn:
            withdrawn_skus = self._withdrawn_sku_ids(conn)
        candidate_cache: dict[str, list[AllocationCandidate]] = {}
        blocked_cache: dict[str, tuple[LineBlockedNotice, ...]] = {}
        for line in lines:
            candidates, blocked = self._build_candidates(search, line, withdrawn_skus)
            candidate_cache[line.line_id] = candidates
            blocked_cache[line.line_id] = blocked

        with self._db.immediate_transaction() as conn:
            sheet_row = conn.execute(
                "SELECT * FROM inquiry_sheets WHERE sheet_id = ?",
                (sheet_id,),
            ).fetchone()

            # Idempotent retry: identical request already produced the latest plan.
            if sheet_row is not None and sheet_row["request_fingerprint"] == fingerprint and not full_rebuild:
                plan = self._read_plan(conn, sheet_id)
                if plan is not None:
                    return self._with_idempotent_flag(plan, True)

            digests = {line.line_id: self._spec_digest(line) for line in lines}
            prior = self._load_active_allocations(conn, sheet_id)
            prior_digests = {
                row["line_id"]: row["spec_digest"]
                for row in self._load_lines(conn, sheet_id)
            }

            # Persist the latest line specifications.
            for line in lines:
                self._upsert_line(conn, sheet_id, line, digests[line.line_id])
            for line_id, blocked in blocked_cache.items():
                conn.execute(
                    "UPDATE inquiry_lines SET blocked_json = ? WHERE sheet_id = ? AND line_id = ?",
                    (json.dumps([n.to_dict() for n in blocked], ensure_ascii=False), sheet_id, line_id),
                )
            line_records = {row["line_id"]: row for row in self._load_lines(conn, sheet_id)}

            if not prior or full_rebuild:
                target_lines = list(line_records.keys())
                default_reason = REASON_FIRST_PLAN if not prior else REASON_FULL_REBUILD
                frozen_lines: set[str] = set()
            else:
                target_lines = []
                frozen_lines = set()
                for line_id in line_records:
                    prior_line = prior.get(line_id)
                    changed = digests.get(line_id) != prior_digests.get(line_id)
                    if changed or prior_line is None or prior_line["state"] in (STATE_SHORTAGE, STATE_INVALIDATED):
                        target_lines.append(line_id)
                    else:
                        frozen_lines.add(line_id)
                default_reason = REASON_REQUEST_CHANGED

            inventory = self._load_inventory_map(conn)
            confirmed_lines = {
                line_id
                for line_id, row in prior.items()
                if row["state"] == STATE_CONFIRMED
            }
            current_holdings = {
                line_id: row["sku_id"]
                for line_id, row in prior.items()
                if row["state"] == STATE_PENDING and row["sku_id"]
            }

            minimal_targets = target_lines if (prior and not full_rebuild) else list(line_records.keys())
            # Minimal-change scope: release only the lines being re-solved; frozen pending and
            # confirmed lines keep their reservations in the inventory layer, which automatically
            # excludes that stock from the solver's available pool.
            for line_id in minimal_targets:
                prior_line = prior.get(line_id)
                if prior_line and prior_line["state"] == STATE_PENDING and prior_line["sku_id"]:
                    self._release(conn, inventory, prior_line["sku_id"], int(prior_line["quantity"]))
                    current_holdings.pop(line_id, None)

            locked_frozen = set(frozen_lines) if (prior and not full_rebuild) else set()
            assignment = self._solve(
                targets=minimal_targets,
                line_records=line_records,
                candidate_map=candidate_cache,
                inventory=inventory,
                current_holdings=current_holdings,
                frozen_lines=locked_frozen,
            )

            # Swap escalation: if the minimal-change solve leaves a shortage, try re-solving every
            # still-pending line globally (confirmed lines stay locked). This is the only path that
            # frees a SKU held by another pending line to cover a part that would otherwise be short.
            displaced_lines: set[str] = set()
            minimal_short = {line_id for line_id in minimal_targets if assignment.get(line_id) is None}
            if prior and not full_rebuild and minimal_short:
                # In-memory snapshot so a rejected escalation cannot leak reservations out of the
                # minimal plan; DB rows are only rewritten when the global swap improves coverage.
                snapshot_inventory = dict(inventory)
                snapshot_holdings = dict(current_holdings)
                for line_id, row in prior.items():
                    if row["state"] == STATE_PENDING and row["sku_id"] and line_id not in minimal_targets:
                        self._adjust_reserved(snapshot_inventory, row["sku_id"], -int(row["quantity"]))
                        snapshot_holdings.pop(line_id, None)
                global_targets = [
                    line_id for line_id in line_records if line_id not in confirmed_lines
                ]
                global_assignment = self._global_solve(
                    movable_pending=global_targets,
                    line_records=line_records,
                    candidate_map=candidate_cache,
                    inventory=snapshot_inventory,
                    current_holdings=snapshot_holdings,
                    locked_lines=set(confirmed_lines),
                )
                global_short = {line_id for line_id in global_targets if global_assignment.get(line_id) is None}
                if len(global_short) < len(minimal_short):
                    inventory.clear()
                    inventory.update(snapshot_inventory)
                    for sku_id in inventory:
                        self._persist_reserved(conn, inventory, sku_id)
                    current_holdings = snapshot_holdings
                    assignment = dict(global_assignment)
                    for line_id, cand in global_assignment.items():
                        held = prior.get(line_id, {}).get("sku_id", "")
                        if held and cand is not None and cand.sku_id != held:
                            displaced_lines.add(line_id)
                    target_lines = global_targets
                    frozen_lines = set(confirmed_lines)

            new_revision = self._latest_revision(conn, sheet_id) + 1
            final_lines: list[LineAllocation] = []
            shortage_lines: list[str] = []
            recomputed_lines: list[str] = []

            for line_id in sorted(line_records):
                record = line_records[line_id]
                qty = int(record["quantity"])
                blocked_notices = blocked_cache.get(line_id, ())
                if line_id in frozen_lines and line_id not in displaced_lines:
                    held = prior[line_id]
                    final_lines.append(
                        LineAllocation(
                            line_id=line_id,
                            state=STATE_CONFIRMED if held["state"] == STATE_CONFIRMED else STATE_PENDING,
                            sku_id=held["sku_id"],
                            canonical_code=held["canonical_code"],
                            quantity=qty,
                            score=float(held["score"]),
                            shortage_reason="",
                            recompute_reason="",
                            displaced=False,
                            cross_series=bool(held["cross_series"]),
                            blocked_candidates=blocked_notices,
                        )
                    )
                    continue

                recomputed_lines.append(line_id)
                prior_line = prior.get(line_id)
                if not prior or full_rebuild:
                    reason = default_reason
                elif line_id in displaced_lines and digests.get(line_id) == prior_digests.get(line_id):
                    # An unchanged line moved only because its SKU was needed to rescue another line.
                    reason = REASON_CROSS_LINE_SWAP
                elif digests.get(line_id) != prior_digests.get(line_id):
                    reason = REASON_REQUEST_CHANGED
                else:
                    reason = default_reason

                cand = assignment.get(line_id)
                held_sku = prior_line["sku_id"] if prior_line and prior_line["state"] == STATE_PENDING else ""
                if cand is None:
                    shortage_lines.append(line_id)
                    reason_text = self._shortage_reason(
                        candidate_cache.get(line_id, []), inventory, blocked_notices
                    )
                    final_lines.append(
                        LineAllocation(
                            line_id=line_id,
                            state=STATE_SHORTAGE,
                            sku_id="",
                            canonical_code="",
                            quantity=qty,
                            score=0.0,
                            shortage_reason=reason_text,
                            recompute_reason=reason,
                            displaced=False,
                            blocked_candidates=blocked_notices,
                        )
                    )
                    continue

                self._reserve(conn, inventory, cand.sku_id, qty)
                displaced = line_id in displaced_lines or bool(held_sku and cand.sku_id != held_sku)
                final_lines.append(
                    LineAllocation(
                        line_id=line_id,
                        state=STATE_PENDING,
                        sku_id=cand.sku_id,
                        canonical_code=cand.canonical_code,
                        quantity=qty,
                        score=cand.score,
                        shortage_reason="",
                        recompute_reason=reason,
                        displaced=displaced,
                        cross_series=cand.cross_series,
                        blocked_candidates=blocked_notices,
                    )
                )

            # Invalidate the superseded revision's rows for full audit history.
            if prior:
                conn.execute(
                    "UPDATE inquiry_allocations SET state = ? WHERE sheet_id = ? AND revision < ?",
                    (STATE_INVALIDATED, sheet_id, new_revision),
                )
            for item in final_lines:
                conn.execute(
                    """
                    INSERT INTO inquiry_allocations
                        (sheet_id, line_id, revision, state, sku_id, canonical_code, quantity,
                         score, shortage_reason, recompute_reason, displaced, cross_series, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sheet_id,
                        item.line_id,
                        new_revision,
                        item.state,
                        item.sku_id,
                        item.canonical_code,
                        item.quantity,
                        item.score,
                        item.shortage_reason,
                        item.recompute_reason,
                        1 if item.displaced else 0,
                        1 if item.cross_series else 0,
                        now_iso,
                    ),
                )

            sheet_status = self._derive_sheet_status(final_lines)
            if sheet_row is None:
                conn.execute(
                    """
                    INSERT INTO inquiry_sheets (sheet_id, sheet_status, revision, request_fingerprint, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (sheet_id, sheet_status, new_revision, fingerprint, now_iso, now_iso),
                )
            else:
                conn.execute(
                    """
                    UPDATE inquiry_sheets
                    SET sheet_status = ?, revision = ?, request_fingerprint = ?, updated_at = ?
                    WHERE sheet_id = ?
                    """,
                    (sheet_status, new_revision, fingerprint, now_iso, sheet_id),
                )

            plan = AllocationPlan(
                sheet_id=sheet_id,
                revision=new_revision,
                sheet_status=sheet_status,
                request_fingerprint=fingerprint,
                idempotent_replay=False,
                recomputed_lines=tuple(recomputed_lines),
                shortage_lines=tuple(shortage_lines),
                lines=tuple(final_lines),
                blocked_catalog={
                    line_id: tuple(blocked_cache.get(line_id, ()))
                    for line_id in sorted(blocked_cache)
                    if blocked_cache.get(line_id)
                },
            )
            return plan

    def _derive_sheet_status(self, lines: list[LineAllocation]) -> str:
        states = {line.state for line in lines}
        if STATE_SHORTAGE in states:
            return SHEET_SHORTAGE
        if states == {STATE_CONFIRMED}:
            return SHEET_CONFIRMED
        if STATE_CONFIRMED in states:
            return SHEET_PARTIAL
        return SHEET_PENDING

    def _with_idempotent_flag(self, plan: AllocationPlan, flag: bool) -> AllocationPlan:
        return AllocationPlan(
            sheet_id=plan.sheet_id,
            revision=plan.revision,
            sheet_status=plan.sheet_status,
            request_fingerprint=plan.request_fingerprint,
            idempotent_replay=flag,
            recomputed_lines=plan.recomputed_lines,
            shortage_lines=plan.shortage_lines,
            lines=plan.lines,
            blocked_catalog=plan.blocked_catalog,
        )

    def _read_plan(self, conn: Any, sheet_id: str) -> AllocationPlan | None:
        sheet_row = conn.execute(
            "SELECT * FROM inquiry_sheets WHERE sheet_id = ?",
            (sheet_id,),
        ).fetchone()
        if sheet_row is None:
            return None
        revision = int(sheet_row["revision"])
        rows = conn.execute(
            "SELECT * FROM inquiry_allocations WHERE sheet_id = ? AND revision = ? ORDER BY line_id ASC",
            (sheet_id, revision),
        ).fetchall()
        line_rows = {row["line_id"]: row for row in self._load_lines(conn, sheet_id)}
        lines: list[LineAllocation] = []
        shortage: list[str] = []
        for row in rows:
            blocked_payload = json.loads(line_rows.get(row["line_id"], {}).get("blocked_json", "[]"))
            notices = tuple(
                LineBlockedNotice(
                    sku_id=str(item.get("sku_id", "")),
                    canonical_code=str(item.get("canonical_code", "")),
                    block_source=str(item.get("block_source", "")),
                    reason=str(item.get("reason", "")),
                )
                for item in blocked_payload
            )
            if row["state"] == STATE_SHORTAGE:
                shortage.append(row["line_id"])
            lines.append(
                LineAllocation(
                    line_id=row["line_id"],
                    state=row["state"],
                    sku_id=row["sku_id"],
                    canonical_code=row["canonical_code"],
                    quantity=int(row["quantity"]),
                    score=float(row["score"]),
                    shortage_reason=row["shortage_reason"],
                    recompute_reason=row["recompute_reason"],
                    displaced=bool(row["displaced"]),
                    cross_series=bool(row["cross_series"]) if "cross_series" in row.keys() else False,
                    blocked_candidates=notices,
                )
            )
        return AllocationPlan(
            sheet_id=sheet_id,
            revision=revision,
            sheet_status=sheet_row["sheet_status"],
            request_fingerprint=sheet_row["request_fingerprint"],
            idempotent_replay=False,
            recomputed_lines=tuple(
                row["line_id"] for row in rows if row["recompute_reason"]
            ),
            shortage_lines=tuple(shortage),
            lines=tuple(lines),
            blocked_catalog={},
        )

    def get_plan(self, sheet_id: str) -> AllocationPlan:
        with self._db.transaction() as conn:
            plan = self._read_plan(conn, sheet_id)
        if plan is None:
            raise KeyError(f"Unknown inquiry sheet: {sheet_id}")
        return plan

    # ------------------------------------------------------------- withdrawal
    def register_withdrawal(
        self,
        withdrawal_id: str,
        sku_id: str,
        withdrawn_qty: int,
        reason: str,
        sheet_id: str = "",
        search: SearchCallback | None = None,
    ) -> WithdrawalReceipt:
        """Record a late supplier withdrawal and invalidate affected pending allocations.

        Only PENDING allocations referencing the withdrawn SKU are invalidated; confirmed
        lines already deducted stock and stay untouched, and every other pending line keeps
        its reservation. When ``search`` is provided the impacted sheet is recomputed in the
        same serialized transaction, allowing cross-line swaps to cover newly created gaps.
        """
        if withdrawn_qty <= 0:
            raise ValueError("withdrawn_qty must be positive")
        now_iso = self._now_iso()
        with self._db.immediate_transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM supplier_withdrawals WHERE withdrawal_id = ?",
                (withdrawal_id,),
            ).fetchone()
            if existing is not None:
                # Idempotent replay of the same supplier event.
                inv = self._load_inventory_map(conn).get(sku_id)
                invalidated = self._pending_lines_for_sku(conn, sheet_id, sku_id)
                return WithdrawalReceipt(
                    withdrawal=SupplierWithdrawal(
                        withdrawal_id=withdrawal_id,
                        sku_id=sku_id,
                        withdrawn_qty=int(existing["withdrawn_qty"]),
                        reason=existing["reason"],
                        received_at=existing["received_at"],
                        sheet_id=existing["sheet_id"],
                    ),
                    idempotent_replay=True,
                    on_hand_after=inv.on_hand_qty if inv else 0,
                    reserved_after=inv.reserved_qty if inv else 0,
                    invalidated_lines=tuple(invalidated),
                    recomputed=False,
                    plan=self._read_plan(conn, sheet_id) if sheet_id else None,
                )

            inv_row = conn.execute(
                "SELECT * FROM bearing_inventory WHERE sku_id = ?",
                (sku_id,),
            ).fetchone()
            if inv_row is None:
                raise KeyError(f"Unknown inventory SKU: {sku_id}")
            on_hand_after = max(0, int(inv_row["on_hand_qty"]) - int(withdrawn_qty))
            conn.execute(
                "UPDATE bearing_inventory SET on_hand_qty = ?, updated_at = ? WHERE sku_id = ?",
                (on_hand_after, now_iso, sku_id),
            )
            conn.execute(
                """
                INSERT INTO supplier_withdrawals
                    (withdrawal_id, sku_id, withdrawn_qty, reason, sheet_id, received_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (withdrawal_id, sku_id, int(withdrawn_qty), reason, sheet_id, now_iso),
            )

            target_sheets = [sheet_id] if sheet_id else [
                row["sheet_id"]
                for row in conn.execute(
                    "SELECT DISTINCT sheet_id FROM inquiry_allocations WHERE state = ? AND sku_id = ?",
                    (STATE_PENDING, sku_id),
                ).fetchall()
            ]
            invalidated_lines: list[str] = []
            for target_sheet in target_sheets:
                lines = self._pending_lines_for_sku(conn, target_sheet, sku_id)
                if not lines:
                    continue
                invalidated_lines.extend(lines)
                revision = self._latest_revision(conn, target_sheet)
                conn.execute(
                    """
                    UPDATE inquiry_allocations
                    SET state = ?
                    WHERE sheet_id = ? AND revision = ? AND state = ? AND sku_id = ?
                    """,
                    (STATE_INVALIDATED, target_sheet, revision, STATE_PENDING, sku_id),
                )
                conn.execute(
                    "UPDATE inquiry_sheets SET updated_at = ? WHERE sheet_id = ?",
                    (now_iso, target_sheet),
                )

            inv = self._load_inventory_map(conn)[sku_id]

        # The IMMEDIATE transaction commits on context exit; the recompute opens its own
        # serialized transaction so the withdrawal is durable even if re-solving fails.
        plan = None
        if search is not None and sheet_id and invalidated_lines:
            plan = self.recompute_after_invalidation(sheet_id, search)

        receipt = WithdrawalReceipt(
            withdrawal=SupplierWithdrawal(
                withdrawal_id=withdrawal_id,
                sku_id=sku_id,
                withdrawn_qty=int(withdrawn_qty),
                reason=reason,
                received_at=now_iso,
                sheet_id=sheet_id,
            ),
            idempotent_replay=False,
            on_hand_after=on_hand_after,
            reserved_after=inv.reserved_qty,
            invalidated_lines=tuple(invalidated_lines),
            recomputed=plan is not None,
            plan=plan,
        )
        return receipt

    def _pending_lines_for_sku(self, conn: Any, sheet_id: str, sku_id: str) -> list[str]:
        if not sheet_id:
            return []
        revision = self._latest_revision(conn, sheet_id)
        rows = conn.execute(
            """
            SELECT line_id FROM inquiry_allocations
            WHERE sheet_id = ? AND revision = ? AND state = ? AND sku_id = ?
            ORDER BY line_id ASC
            """,
            (sheet_id, revision, STATE_PENDING, sku_id),
        ).fetchall()
        return [row["line_id"] for row in rows]

    def recompute_after_invalidation(
        self,
        sheet_id: str,
        search: SearchCallback,
    ) -> AllocationPlan:
        """Re-solve only invalidated lines, preserving every other pending/confirmed line."""
        with self._db.transaction() as conn:
            sheet_row = conn.execute(
                "SELECT * FROM inquiry_sheets WHERE sheet_id = ?",
                (sheet_id,),
            ).fetchone()
            if sheet_row is None:
                raise KeyError(f"Unknown inquiry sheet: {sheet_id}")
            line_rows = self._load_lines(conn, sheet_id)
            specs = [
                InquiryLineSpec(
                    line_id=row["line_id"],
                    raw_query=row["raw_query"],
                    scene=row["scene"],
                    required_bore_mm=row["required_bore_mm"],
                    required_dynamic_kn=row["required_dynamic_kn"],
                    quantity=int(row["quantity"]),
                    top_k=int(row["top_k"]),
                )
                for row in line_rows
            ]
            withdrawn_skus = self._withdrawn_sku_ids(conn)

        candidate_cache: dict[str, list[AllocationCandidate]] = {}
        blocked_cache: dict[str, tuple[LineBlockedNotice, ...]] = {}
        for spec in specs:
            candidates, blocked = self._build_candidates(search, spec, withdrawn_skus)
            candidate_cache[spec.line_id] = candidates
            blocked_cache[spec.line_id] = blocked

        now_iso = self._now_iso()
        with self._db.immediate_transaction() as conn:
            prior = self._load_active_allocations(conn, sheet_id)
            line_records = {row["line_id"]: row for row in self._load_lines(conn, sheet_id)}
            target_lines = [
                line_id
                for line_id, row in prior.items()
                if row["state"] == STATE_INVALIDATED
            ]
            if not target_lines:
                plan = self._read_plan(conn, sheet_id)
                return self._with_idempotent_flag(plan, True)
            directly_invalidated = set(target_lines)

            frozen_lines = {line_id for line_id in prior if line_id not in target_lines}
            confirmed_lines = {
                line_id
                for line_id, row in prior.items()
                if row["state"] == STATE_CONFIRMED
            }
            inventory = self._load_inventory_map(conn)
            current_holdings = {
                line_id: row["sku_id"]
                for line_id, row in prior.items()
                if row["state"] == STATE_PENDING and row["sku_id"]
            }
            # Minimal scope: release only the invalidated lines; every other pending/confirmed
            # line keeps its reservation, so its stock stays excluded from the available pool.
            for line_id in target_lines:
                prior_line = prior[line_id]
                if prior_line["sku_id"]:
                    held = inventory.get(prior_line["sku_id"])
                    if held and held.reserved_qty > 0:
                        self._release(conn, inventory, prior_line["sku_id"], int(prior_line["quantity"]))
                    current_holdings.pop(line_id, None)

            # Minimal-change solve: only the invalidated lines move, all others stay frozen.
            assignment = self._solve(
                targets=target_lines,
                line_records=line_records,
                candidate_map=candidate_cache,
                inventory=inventory,
                current_holdings=current_holdings,
                frozen_lines=set(frozen_lines),
            )

            # Swap escalation when the minimal solve cannot cover an invalidated line.
            displaced_lines: set[str] = set()
            minimal_short = {line_id for line_id in target_lines if assignment.get(line_id) is None}
            if minimal_short:
                # Work on an in-memory snapshot so a rejected escalation leaves the minimal plan's
                # persisted reservations untouched. Only commit to the DB when the swap improves.
                snapshot_inventory = dict(inventory)
                snapshot_holdings = dict(current_holdings)
                for line_id, row in prior.items():
                    if row["state"] == STATE_PENDING and row["sku_id"] and line_id not in target_lines:
                        self._adjust_reserved(snapshot_inventory, row["sku_id"], -int(row["quantity"]))
                        snapshot_holdings.pop(line_id, None)
                global_targets = [
                    line_id for line_id in line_records if line_id not in confirmed_lines
                ]
                global_assignment = self._global_solve(
                    movable_pending=global_targets,
                    line_records=line_records,
                    candidate_map=candidate_cache,
                    inventory=snapshot_inventory,
                    current_holdings=snapshot_holdings,
                    locked_lines=set(confirmed_lines),
                )
                global_short = {
                    line_id for line_id in global_targets if global_assignment.get(line_id) is None
                }
                if len(global_short) < len(minimal_short):
                    inventory.clear()
                    inventory.update(snapshot_inventory)
                    for sku_id in inventory:
                        self._persist_reserved(conn, inventory, sku_id)
                    current_holdings = snapshot_holdings
                    assignment = dict(global_assignment)
                    for line_id, cand in global_assignment.items():
                        held = prior.get(line_id, {}).get("sku_id", "")
                        if held and cand is not None and cand.sku_id != held:
                            displaced_lines.add(line_id)
                    target_lines = global_targets
                    frozen_lines = set(confirmed_lines)

            new_revision = self._latest_revision(conn, sheet_id) + 1
            final_lines: list[LineAllocation] = []
            shortage_lines: list[str] = []
            for line_id in sorted(line_records):
                record = line_records[line_id]
                qty = int(record["quantity"])
                blocked_notices = blocked_cache.get(line_id, ())
                if line_id in frozen_lines and line_id not in displaced_lines:
                    held = prior[line_id]
                    final_lines.append(
                        LineAllocation(
                            line_id=line_id,
                            state=held["state"],
                            sku_id=held["sku_id"],
                            canonical_code=held["canonical_code"],
                            quantity=qty,
                            score=float(held["score"]),
                            shortage_reason=held["shortage_reason"],
                            recompute_reason="",
                            displaced=False,
                            cross_series=bool(held["cross_series"]),
                            blocked_candidates=blocked_notices,
                        )
                    )
                    continue
                cand = assignment.get(line_id)
                held_sku = prior.get(line_id, {}).get("sku_id", "")
                if cand is None:
                    shortage_lines.append(line_id)
                    reason_text = self._shortage_reason(
                        candidate_cache.get(line_id, []), inventory, blocked_notices
                    )
                    final_lines.append(
                        LineAllocation(
                            line_id=line_id,
                            state=STATE_SHORTAGE,
                            sku_id="",
                            canonical_code="",
                            quantity=qty,
                            score=0.0,
                            shortage_reason=reason_text,
                            recompute_reason=(
                                REASON_WITHDRAWAL
                                if line_id in directly_invalidated
                                else REASON_CROSS_LINE_SWAP
                            ),
                            displaced=False,
                            blocked_candidates=blocked_notices,
                        )
                    )
                    continue
                self._reserve(conn, inventory, cand.sku_id, qty)
                displaced = line_id in displaced_lines or bool(held_sku and cand.sku_id != held_sku)
                line_reason = (
                    REASON_WITHDRAWAL
                    if line_id in directly_invalidated
                    else REASON_CROSS_LINE_SWAP
                )
                final_lines.append(
                    LineAllocation(
                        line_id=line_id,
                        state=STATE_PENDING,
                        sku_id=cand.sku_id,
                        canonical_code=cand.canonical_code,
                        quantity=qty,
                        score=cand.score,
                        shortage_reason="",
                        recompute_reason=line_reason,
                        displaced=displaced,
                        cross_series=cand.cross_series,
                        blocked_candidates=blocked_notices,
                    )
                )

            conn.execute(
                "UPDATE inquiry_allocations SET state = ? WHERE sheet_id = ? AND revision < ?",
                (STATE_INVALIDATED, sheet_id, new_revision),
            )
            for line_id, blocked in blocked_cache.items():
                conn.execute(
                    "UPDATE inquiry_lines SET blocked_json = ? WHERE sheet_id = ? AND line_id = ?",
                    (json.dumps([n.to_dict() for n in blocked], ensure_ascii=False), sheet_id, line_id),
                )
            for item in final_lines:
                conn.execute(
                    """
                    INSERT INTO inquiry_allocations
                        (sheet_id, line_id, revision, state, sku_id, canonical_code, quantity,
                         score, shortage_reason, recompute_reason, displaced, cross_series, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sheet_id,
                        item.line_id,
                        new_revision,
                        item.state,
                        item.sku_id,
                        item.canonical_code,
                        item.quantity,
                        item.score,
                        item.shortage_reason,
                        item.recompute_reason,
                        1 if item.displaced else 0,
                        1 if item.cross_series else 0,
                        now_iso,
                    ),
                )
            sheet_status = self._derive_sheet_status(final_lines)
            conn.execute(
                "UPDATE inquiry_sheets SET sheet_status = ?, revision = ?, updated_at = ? WHERE sheet_id = ?",
                (sheet_status, new_revision, now_iso, sheet_id),
            )
            return AllocationPlan(
                sheet_id=sheet_id,
                revision=new_revision,
                sheet_status=sheet_status,
                request_fingerprint=sheet_row["request_fingerprint"],
                idempotent_replay=False,
                recomputed_lines=tuple(target_lines),
                shortage_lines=tuple(shortage_lines),
                lines=tuple(final_lines),
                blocked_catalog={
                    line_id: tuple(blocked_cache.get(line_id, ()))
                    for line_id in sorted(blocked_cache)
                    if blocked_cache.get(line_id)
                },
            )

    # ------------------------------------------------------------- confirm all
    def confirm_sheet(self, sheet_id: str, expected_revision: int | None = None) -> AllocationPlan:
        """Confirm every pending line of the sheet and deduct reserved stock.

        Shortage lines leave the sheet in PARTIAL/SHORTAGE state. Replaying a confirmation
        is idempotent; passing a stale ``expected_revision`` raises instead of silently
        confirming a newer plan.
        """
        now_iso = self._now_iso()
        with self._db.immediate_transaction() as conn:
            sheet_row = conn.execute(
                "SELECT * FROM inquiry_sheets WHERE sheet_id = ?",
                (sheet_id,),
            ).fetchone()
            if sheet_row is None:
                raise KeyError(f"Unknown inquiry sheet: {sheet_id}")
            current_revision = int(sheet_row["revision"])
            if expected_revision is not None and expected_revision != current_revision:
                raise StaleAllocationRevisionError(sheet_id, expected_revision, current_revision)

            revision = current_revision
            rows = conn.execute(
                "SELECT * FROM inquiry_allocations WHERE sheet_id = ? AND revision = ? ORDER BY line_id ASC",
                (sheet_id, revision),
            ).fetchall()
            inventory = self._load_inventory_map(conn)
            line_rows = {row["line_id"]: row for row in self._load_lines(conn, sheet_id)}

            confirmed_already = bool(rows) and all(row["state"] == STATE_CONFIRMED for row in rows)
            final_lines: list[LineAllocation] = []
            shortage_lines: list[str] = []
            for row in rows:
                blocked_payload = json.loads(line_rows.get(row["line_id"], {}).get("blocked_json", "[]"))
                notices = tuple(
                    LineBlockedNotice(
                        sku_id=str(item.get("sku_id", "")),
                        canonical_code=str(item.get("canonical_code", "")),
                        block_source=str(item.get("block_source", "")),
                        reason=str(item.get("reason", "")),
                    )
                    for item in blocked_payload
                )
                state = row["state"]
                if state == STATE_PENDING:
                    sku = inventory.get(row["sku_id"])
                    qty = int(row["quantity"])
                    # The tentative reservation already set this stock aside, so confirmation
                    # validates against total on-hand, not free (available) quantity.
                    if sku is None or sku.on_hand_qty < qty:
                        raise RuntimeError(
                            f"Cannot confirm line {row['line_id']}: on-hand stock for "
                            f"{row['sku_id']} no longer covers reserved quantity"
                        )
                    # Deduct both on-hand and the tentative reservation.
                    new_on_hand = sku.on_hand_qty - qty
                    new_reserved = max(0, sku.reserved_qty - qty)
                    conn.execute(
                        "UPDATE bearing_inventory SET on_hand_qty = ?, reserved_qty = ?, updated_at = ? WHERE sku_id = ?",
                        (new_on_hand, new_reserved, now_iso, row["sku_id"]),
                    )
                    inventory[row["sku_id"]] = InventorySku(
                        sku_id=sku.sku_id,
                        canonical_code=sku.canonical_code,
                        on_hand_qty=new_on_hand,
                        reserved_qty=new_reserved,
                    )
                    state = STATE_CONFIRMED
                    conn.execute(
                        "UPDATE inquiry_allocations SET state = ? WHERE allocation_id = ?",
                        (STATE_CONFIRMED, row["allocation_id"]),
                    )
                if state == STATE_SHORTAGE:
                    shortage_lines.append(row["line_id"])
                final_lines.append(
                    LineAllocation(
                        line_id=row["line_id"],
                        state=state,
                        sku_id=row["sku_id"],
                        canonical_code=row["canonical_code"],
                        quantity=int(row["quantity"]),
                        score=float(row["score"]),
                        shortage_reason=row["shortage_reason"],
                        recompute_reason=row["recompute_reason"],
                        displaced=bool(row["displaced"]),
                        cross_series=bool(row["cross_series"]) if "cross_series" in row.keys() else False,
                        blocked_candidates=notices,
                    )
                )

            sheet_status = self._derive_sheet_status(final_lines)
            conn.execute(
                "UPDATE inquiry_sheets SET sheet_status = ?, updated_at = ? WHERE sheet_id = ?",
                (sheet_status, now_iso, sheet_id),
            )
            return AllocationPlan(
                sheet_id=sheet_id,
                revision=revision,
                sheet_status=sheet_status,
                request_fingerprint=sheet_row["request_fingerprint"],
                idempotent_replay=confirmed_already,
                recomputed_lines=(),
                shortage_lines=tuple(shortage_lines),
                lines=tuple(final_lines),
                blocked_catalog={},
            )

    def list_withdrawals(self) -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM supplier_withdrawals ORDER BY received_at ASC, withdrawal_id ASC"
            ).fetchall()
        return [dict(row) for row in rows]
