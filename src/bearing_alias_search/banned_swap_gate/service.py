"""Banned bearing swap gate with duplicate-key conflict attribution (TRAP-14) and scene guards."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bearing_alias_search.banned_swap_gate.contracts import (
    BannedSwapRule,
    BlockedCandidateNotice,
    GateEvaluationResult,
    RuleConflictRecord,
    RuleImportReport,
)
from bearing_alias_search.catalog_db import BearingCatalogDB, atomic_write_json
from bearing_alias_search.load_compat_scorer.contracts import ScoredBearingCandidate


PRECISION_ORDER = {"P0": 0, "P6": 1, "P5": 2, "P4": 3, "P4A": 3, "P4S": 4, "SP": 4, "ABEC7": 3, "UP": 5}
CLEARANCE_ORDER = {"C2": 0, "CN": 1, "CM": 2, "C3": 2, "C3HT": 3, "C4": 4, "C5": 5}
DECISION_SEVERITY = {"BLOCK": 3, "WARN": 2, "ALLOW": 1}


class BannedSwapGateService:
    """Enforces industrial swap bans, resolves duplicate rule-key conflicts explicitly, and blocks hazardous scenes."""

    def __init__(
        self,
        db: BearingCatalogDB,
        standards_matrix: dict[str, Any] | None = None,
    ) -> None:
        self._db = db
        matrix = standards_matrix or {}
        self._scene_policies: dict[str, dict[str, Any]] = matrix.get("scene_policies") or {}
        self._authority_rank: dict[str, int] = matrix.get("standard_authority_rank") or {
            "ISO": 4,
            "DIN": 3,
            "JIS": 2,
            "GB": 1,
        }

    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _rule_priority_tuple(self, rule: BannedSwapRule) -> tuple[int, int, int]:
        decision_score = DECISION_SEVERITY.get(rule.decision.upper(), 0)
        auth_score = self._authority_rank.get(rule.standard.upper(), 0)
        temp_strictness = -int(rule.max_temp_c)
        return (decision_score, auth_score, temp_strictness)

    def _values_conflict(self, left: BannedSwapRule, right: BannedSwapRule) -> bool:
        return (
            left.decision.upper() != right.decision.upper()
            or int(left.max_temp_c) != int(right.max_temp_c)
        )

    def _arbitrate_duplicate(self, existing: BannedSwapRule, incoming: BannedSwapRule) -> tuple[BannedSwapRule, BannedSwapRule, str]:
        """Choose winning rule deterministically on duplicate business key conflict (TRAP-14)."""
        left_rank = self._rule_priority_tuple(existing)
        right_rank = self._rule_priority_tuple(incoming)
        if right_rank > left_rank:
            winner, loser = incoming, existing
        else:
            winner, loser = existing, incoming
        reason = (
            f"Retained {winner.standard}/{winner.decision} (max_temp={winner.max_temp_c}C) "
            f"over {loser.standard}/{loser.decision} (max_temp={loser.max_temp_c}C): "
            "stricter block decision and higher standard authority take precedence"
        )
        return winner, loser, reason

    def import_rules(self, rules: list[BannedSwapRule]) -> RuleImportReport:
        """Persist swap rules while recording duplicate business-key value conflicts without silent overwrite (TRAP-14)."""
        now_iso = self._now_iso()
        conflicts: list[RuleConflictRecord] = []
        imported = 0
        with self._db.transaction() as conn:
            existing_rows = conn.execute("SELECT * FROM banned_swap_rules").fetchall()
            known: dict[str, BannedSwapRule] = {
                row["rule_key"]: BannedSwapRule(
                    source_code=row["source_code"],
                    target_code=row["target_code"],
                    scene=row["scene"],
                    decision=row["decision"],
                    max_temp_c=int(row["max_temp_c"]),
                    standard=row["standard"],
                    reason=row["reason"],
                )
                for row in existing_rows
            }
            for incoming in rules:
                key = incoming.rule_key
                if key in known:
                    existing = known[key]
                    if self._values_conflict(existing, incoming):
                        winner, loser, resolution = self._arbitrate_duplicate(existing, incoming)
                        known[key] = winner
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO banned_swap_rules
                            (rule_key, source_code, target_code, scene, decision, max_temp_c, standard, reason, arbitration_note)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                winner.rule_key,
                                winner.source_code.upper(),
                                winner.target_code.upper(),
                                winner.scene.lower(),
                                winner.decision.upper(),
                                int(winner.max_temp_c),
                                winner.standard.upper(),
                                winner.reason,
                                resolution,
                            ),
                        )
                        conflict_rec = RuleConflictRecord(
                            rule_key=key,
                            kept_standard=winner.standard.upper(),
                            kept_decision=winner.decision.upper(),
                            dropped_standard=loser.standard.upper(),
                            dropped_decision=loser.decision.upper(),
                            resolution_reason=resolution,
                            recorded_at=now_iso,
                        )
                        conflicts.append(conflict_rec)
                        conn.execute(
                            """
                            INSERT INTO banned_swap_conflicts
                            (rule_key, kept_standard, kept_decision, dropped_standard, dropped_decision, resolution_reason, payload_json, recorded_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                conflict_rec.rule_key,
                                conflict_rec.kept_standard,
                                conflict_rec.kept_decision,
                                conflict_rec.dropped_standard,
                                conflict_rec.dropped_decision,
                                conflict_rec.resolution_reason,
                                json.dumps(
                                    {"kept": winner.to_dict(), "dropped": loser.to_dict()},
                                    ensure_ascii=False,
                                ),
                                now_iso,
                            ),
                        )
                        imported += 1
                    continue
                known[key] = incoming
                conn.execute(
                    """
                    INSERT INTO banned_swap_rules
                    (rule_key, source_code, target_code, scene, decision, max_temp_c, standard, reason, arbitration_note)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        incoming.rule_key,
                        incoming.source_code.upper(),
                        incoming.target_code.upper(),
                        incoming.scene.lower(),
                        incoming.decision.upper(),
                        int(incoming.max_temp_c),
                        incoming.standard.upper(),
                        incoming.reason,
                        "INITIAL_INSERT",
                    ),
                )
                imported += 1
        return RuleImportReport(
            imported_count=imported,
            conflict_count=len(conflicts),
            conflicts=tuple(conflicts),
        )

    def list_conflicts(self) -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM banned_swap_conflicts ORDER BY conflict_id ASC"
            ).fetchall()
        return [
            {
                "conflict_id": int(row["conflict_id"]),
                "rule_key": row["rule_key"],
                "kept_standard": row["kept_standard"],
                "kept_decision": row["kept_decision"],
                "dropped_standard": row["dropped_standard"],
                "dropped_decision": row["dropped_decision"],
                "resolution_reason": row["resolution_reason"],
                "details": json.loads(row["payload_json"]),
                "recorded_at": row["recorded_at"],
            }
            for row in rows
        ]

    def export_conflicts_json(self, output_path: str | Path) -> Path:
        conflicts = self.list_conflicts()
        return atomic_write_json(
            Path(output_path),
            {"conflict_count": len(conflicts), "conflicts": conflicts},
        )

    def _load_scene_rules(self, scene: str) -> list[BannedSwapRule]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM banned_swap_rules WHERE scene = ? ORDER BY rule_key ASC",
                (scene.lower(),),
            ).fetchall()
        return [
            BannedSwapRule(
                source_code=row["source_code"],
                target_code=row["target_code"],
                scene=row["scene"],
                decision=row["decision"],
                max_temp_c=int(row["max_temp_c"]),
                standard=row["standard"],
                reason=row["reason"],
            )
            for row in rows
        ]

    def _check_scene_policy(self, candidate: ScoredBearingCandidate, scene: str) -> str | None:
        policy = self._scene_policies.get(scene.lower())
        if not policy:
            return None
        sku = candidate.sku
        min_temp = policy.get("min_temp_c")
        if min_temp is not None and sku.max_temp_c < int(min_temp):
            return f"Scene {scene} requires >= {min_temp}C thermal rating, but {sku.canonical_code} is limited to {sku.max_temp_c}C"
        forbidden_seals = {s.upper() for s in policy.get("forbidden_seals", [])}
        if sku.seal.upper() in forbidden_seals:
            return f"Scene {scene} prohibits seal {sku.seal} on {sku.canonical_code}"
        forbidden_cages = {c.upper() for c in policy.get("forbidden_cages", [])}
        if sku.cage.upper() in forbidden_cages:
            return f"Scene {scene} prohibits cage {sku.cage} on {sku.canonical_code}"
        forbidden_clearances = {cl.upper() for cl in policy.get("forbidden_clearances", [])}
        if sku.clearance.upper() in forbidden_clearances:
            return f"Scene {scene} prohibits clearance {sku.clearance} on {sku.canonical_code}"
        min_prec = policy.get("min_precision_rank")
        if min_prec is not None:
            actual_rank = PRECISION_ORDER.get(sku.precision_grade.upper(), 0)
            if actual_rank < int(min_prec):
                return f"Scene {scene} requires precision rank >= {min_prec}, got {sku.precision_grade}"
        req_clearance = policy.get("required_min_clearance")
        if req_clearance:
            if CLEARANCE_ORDER.get(sku.clearance.upper(), 0) < CLEARANCE_ORDER.get(req_clearance.upper(), 0):
                return f"Scene {scene} requires minimum clearance {req_clearance}, got {sku.clearance}"
        return None

    def evaluate_candidates(
        self,
        candidates: tuple[ScoredBearingCandidate, ...] | list[ScoredBearingCandidate],
        scene: str,
        source_hint: str = "",
    ) -> GateEvaluationResult:
        """Filter scored bearing candidates against persisted swap bans and thermal/precision scene guards."""
        scene_norm = scene.lower()
        rules = self._load_scene_rules(scene_norm)
        approved: list[ScoredBearingCandidate] = []
        blocked: list[BlockedCandidateNotice] = []
        source_upper = source_hint.upper()

        for cand in candidates:
            target_upper = cand.sku.canonical_code.upper()
            matched_rule: BannedSwapRule | None = None
            for rule in rules:
                if rule.decision.upper() != "BLOCK":
                    continue
                if rule.target_code.upper() == target_upper and (
                    not source_upper or rule.source_code.upper() == source_upper or source_upper in rule.source_code.upper()
                ):
                    matched_rule = rule
                    break
            if matched_rule is not None:
                blocked.append(
                    BlockedCandidateNotice(
                        sku_id=cand.sku.sku_id,
                        canonical_code=cand.sku.canonical_code,
                        scene=scene_norm,
                        block_source=f"EXPLICIT_RULE:{matched_rule.rule_key}",
                        reason=matched_rule.reason,
                    )
                )
                continue
            policy_violation = self._check_scene_policy(cand, scene_norm)
            if policy_violation is not None:
                blocked.append(
                    BlockedCandidateNotice(
                        sku_id=cand.sku.sku_id,
                        canonical_code=cand.sku.canonical_code,
                        scene=scene_norm,
                        block_source=f"SCENE_POLICY:{scene_norm}",
                        reason=policy_violation,
                    )
                )
                continue
            approved.append(cand)

        conflict_count = len(self.list_conflicts())
        return GateEvaluationResult(
            scene=scene_norm,
            approved=tuple(approved),
            blocked=tuple(blocked),
            active_conflict_count=conflict_count,
        )
