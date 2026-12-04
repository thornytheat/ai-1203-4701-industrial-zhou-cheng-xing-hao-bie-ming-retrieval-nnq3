"""Data contracts and domain exceptions for whole-inquiry-sheet bearing allocation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class StaleAllocationRevisionError(RuntimeError):
    """Raised when a confirmation carries an allocation revision older than the persisted plan."""

    def __init__(self, sheet_id: str, expected_revision: int, actual_revision: int) -> None:
        self.sheet_id = sheet_id
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            f"STALE_ALLOCATION_REVISION for {sheet_id}: "
            f"expected_revision={expected_revision}, actual_revision={actual_revision}"
        )


# Allocation lifecycle states -------------------------------------------------
STATE_PENDING = "PENDING"          # tentatively reserved, awaiting confirmation
STATE_CONFIRMED = "CONFIRMED"      # stock deducted, order line locked
STATE_SHORTAGE = "SHORTAGE"        # no gate-approved SKU with free inventory
STATE_INVALIDATED = "INVALIDATED"  # superseded by supplier withdrawal or a newer plan

# Sheet-level statuses --------------------------------------------------------
SHEET_PENDING = "PENDING"          # at least one line still tentatively reserved
SHEET_PARTIAL = "PARTIAL"          # some lines confirmed/short, work remains
SHEET_CONFIRMED = "CONFIRMED"      # every active line confirmed
SHEET_SHORTAGE = "SHORTAGE"        # latest plan contains one or more shortage lines

# Recompute reason tags -------------------------------------------------------
REASON_FIRST_PLAN = "FIRST_PLAN"
REASON_REQUEST_CHANGED = "REQUEST_CHANGED"
REASON_WITHDRAWAL = "SUPPLIER_WITHDRAWAL"
REASON_CROSS_LINE_SWAP = "CROSS_LINE_SWAP"
REASON_FULL_REBUILD = "FULL_REBUILD"
REASON_IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"


@dataclass(frozen=True)
class InventorySku:
    sku_id: str
    canonical_code: str
    on_hand_qty: int
    reserved_qty: int

    @property
    def available_qty(self) -> int:
        return int(self.on_hand_qty) - int(self.reserved_qty)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "canonical_code": self.canonical_code,
            "on_hand_qty": self.on_hand_qty,
            "reserved_qty": self.reserved_qty,
            "available_qty": self.available_qty,
        }


@dataclass(frozen=True)
class InquiryLineSpec:
    line_id: str
    raw_query: str
    scene: str = "general_motor"
    required_bore_mm: float | None = None
    required_dynamic_kn: float | None = None
    quantity: int = 1
    top_k: int = 8

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "raw_query": self.raw_query,
            "scene": self.scene,
            "required_bore_mm": self.required_bore_mm,
            "required_dynamic_kn": self.required_dynamic_kn,
            "quantity": self.quantity,
            "top_k": self.top_k,
        }


@dataclass(frozen=True)
class AllocationCandidate:
    """A gate-approved recommendation eligible to fill an inquiry line."""

    sku_id: str
    canonical_code: str
    score: float
    rank: int
    base_series: str = ""
    cross_series: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "canonical_code": self.canonical_code,
            "score": round(self.score, 6),
            "rank": self.rank,
            "base_series": self.base_series,
            "cross_series": self.cross_series,
        }


@dataclass(frozen=True)
class LineBlockedNotice:
    """A recommendation that failed the banned-swap gate and therefore cannot fill the line."""

    sku_id: str
    canonical_code: str
    block_source: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "canonical_code": self.canonical_code,
            "block_source": self.block_source,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LineAllocation:
    line_id: str
    state: str
    sku_id: str
    canonical_code: str
    quantity: int
    score: float
    shortage_reason: str
    recompute_reason: str
    displaced: bool
    cross_series: bool = False
    blocked_candidates: tuple[LineBlockedNotice, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "state": self.state,
            "sku_id": self.sku_id,
            "canonical_code": self.canonical_code,
            "quantity": self.quantity,
            "score": round(self.score, 6),
            "shortage_reason": self.shortage_reason,
            "recompute_reason": self.recompute_reason,
            "displaced": self.displaced,
            "cross_series": self.cross_series,
            "blocked_candidates": [notice.to_dict() for notice in self.blocked_candidates],
        }


@dataclass(frozen=True)
class SupplierWithdrawal:
    withdrawal_id: str
    sku_id: str
    withdrawn_qty: int
    reason: str
    received_at: str
    sheet_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "withdrawal_id": self.withdrawal_id,
            "sku_id": self.sku_id,
            "withdrawn_qty": self.withdrawn_qty,
            "reason": self.reason,
            "received_at": self.received_at,
            "sheet_id": self.sheet_id,
        }


@dataclass(frozen=True)
class WithdrawalReceipt:
    withdrawal: SupplierWithdrawal
    idempotent_replay: bool
    on_hand_after: int
    reserved_after: int
    invalidated_lines: tuple[str, ...]
    recomputed: bool
    plan: "AllocationPlan | None" = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "withdrawal": self.withdrawal.to_dict(),
            "idempotent_replay": self.idempotent_replay,
            "on_hand_after": self.on_hand_after,
            "reserved_after": self.reserved_after,
            "invalidated_lines": list(self.invalidated_lines),
            "recomputed": self.recomputed,
            "plan": self.plan.to_dict() if self.plan is not None else None,
        }


@dataclass(frozen=True)
class AllocationPlan:
    sheet_id: str
    revision: int
    sheet_status: str
    request_fingerprint: str
    idempotent_replay: bool
    recomputed_lines: tuple[str, ...]
    shortage_lines: tuple[str, ...]
    lines: tuple[LineAllocation, ...]
    blocked_catalog: dict[str, tuple[LineBlockedNotice, ...]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sheet_id": self.sheet_id,
            "revision": self.revision,
            "sheet_status": self.sheet_status,
            "request_fingerprint": self.request_fingerprint,
            "idempotent_replay": self.idempotent_replay,
            "recomputed_lines": list(self.recomputed_lines),
            "shortage_lines": list(self.shortage_lines),
            "line_count": len(self.lines),
            "lines": [line.to_dict() for line in self.lines],
            "blocked_catalog": {
                key: [notice.to_dict() for notice in notices]
                for key, notices in sorted(self.blocked_catalog.items())
            },
        }
