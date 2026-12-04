"""End-to-end bearing alias search orchestrator tying all seven domain modules together."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from bearing_alias_search.banned_swap_gate.contracts import BannedSwapRule
from bearing_alias_search.banned_swap_gate.service import BannedSwapGateService
from bearing_alias_search.bearing_inverted.contracts import RetrievalSpecRequest
from bearing_alias_search.bearing_inverted.service import BearingInvertedService
from bearing_alias_search.catalog_db import BearingCatalogDB
from bearing_alias_search.iso_code_lexer.service import IsoCodeLexerService
from bearing_alias_search.load_compat_scorer.service import LoadCompatScorerService
from bearing_alias_search.query_trace_audit.service import QueryTraceAuditService
from bearing_alias_search.suffix_rewriter.service import SuffixRewriterService
from bearing_alias_search.synonym_ledger.contracts import AliasEntry, LexiconPublishRequest
from bearing_alias_search.synonym_ledger.service import SynonymLedgerService


class BearingSearchPipeline:
    """Coordinates lexing, versioned rewrite, inverted retrieval, scoring, swap gating, and trace auditing."""

    def __init__(
        self,
        db_path: str | Path,
        config_dir: str | Path,
        audit_dir: str | Path,
    ) -> None:
        self.db = BearingCatalogDB(db_path)
        self.config_dir = Path(config_dir)
        self.audit_dir = Path(audit_dir)
        self.standards_matrix, self.scoring_policy, self.config_hash = self.db.load_config_bundle(
            self.config_dir
        )
        self.lexer = IsoCodeLexerService(self.standards_matrix)
        self.ledger = SynonymLedgerService(self.db)
        self.rewriter = SuffixRewriterService(
            ledger=self.ledger,
            code_version=str(self.standards_matrix.get("engine_code_version", "bas-2026.12.1")),
            config_hash=self.config_hash,
        )
        self.retriever = BearingInvertedService(self.db, self.scoring_policy)
        self.scorer = LoadCompatScorerService(self.scoring_policy)
        self.gate = BannedSwapGateService(self.db, self.standards_matrix)
        self.audit = QueryTraceAuditService(self.db, self.audit_dir)

    def seed_from_directory(self, sample_dir: str | Path) -> dict[str, Any]:
        sample_root = Path(sample_dir)
        catalog_rows = json.loads((sample_root / "bearing_catalog.json").read_text(encoding="utf-8"))
        alias_doc = json.loads((sample_root / "standard_aliases_v1.json").read_text(encoding="utf-8"))

        sku_count = self.retriever.ingest_catalog(catalog_rows)
        entries = tuple(
            AliasEntry(
                alias_token=item["alias_token"],
                canonical_token=item["canonical_token"],
                standard=item["standard"],
                category=item["category"],
            )
            for item in alias_doc["entries"]
        )
        existing_versions = self.ledger.list_versions(alias_doc["family"])
        if not existing_versions:
            pub_result = self.ledger.publish_version(
                LexiconPublishRequest(
                    family=alias_doc["family"],
                    version_tag=alias_doc["version_tag"],
                    effective_from=alias_doc["effective_from"],
                    effective_to=alias_doc["effective_to"],
                    author=alias_doc["author"],
                    entries=entries,
                    expected_lock=0,
                )
            )
            published_tag = pub_result.version_tag
        else:
            published_tag = self.ledger.get_active_version(alias_doc["family"]).version_tag

        swap_rules = [
            BannedSwapRule(
                source_code=r["source_code"],
                target_code=r["target_code"],
                scene=r["scene"],
                decision=r["decision"],
                max_temp_c=int(r["max_temp_c"]),
                standard=r["standard"],
                reason=r["reason"],
            )
            for r in alias_doc.get("banned_swaps", [])
        ]
        rule_report = self.gate.import_rules(swap_rules)
        return {
            "catalog_skus": sku_count,
            "active_lexicon": published_tag,
            "rules_imported": rule_report.imported_count,
            "rule_conflicts": rule_report.conflict_count,
            "journal_mode": self.db.journal_mode(),
        }

    def search_query(
        self,
        raw_query: str,
        scene: str = "general_motor",
        required_bore_mm: float | None = None,
        required_dynamic_kn: float | None = None,
        top_k: int = 8,
        query_id: str = "Q-LIVE",
        family: str = "ISO_MULTI_STD",
        enable_ips: bool = True,
    ) -> dict[str, Any]:
        lexed = self.lexer.lex(raw_query)
        offset_spans = self.lexer.extract_verified_spans(raw_query)
        expansion = self.rewriter.rewrite(lexed, family=family)
        retrieval = self.retriever.retrieve(
            RetrievalSpecRequest(
                query_id=query_id,
                expanded_tokens=expansion.expanded_tokens,
                canonical_series=expansion.canonical_series,
                required_bore_mm=required_bore_mm,
                required_dynamic_kn=required_dynamic_kn,
                top_k=top_k,
            )
        )
        scoring = self.scorer.score_candidates(
            retrieval.hits,
            required_dynamic_kn=required_dynamic_kn,
            enable_ips=enable_ips,
        )
        gate_res = self.gate.evaluate_candidates(
            scoring.candidates,
            scene=scene,
            source_hint=expansion.canonical_series,
        )
        trace_rec = self.audit.record_trace(
            expansion=expansion,
            gate_result=gate_res,
            status_code=retrieval.status_code,
            offset_spans=offset_spans,
        )
        return {
            "trace_id": trace_rec.trace_id,
            "status_code": retrieval.status_code,
            "lexicon_version": expansion.lexicon_version_tag,
            "lexicon_hash": expansion.lexicon_content_hash,
            "config_hash": self.config_hash,
            "lexed": lexed.to_dict(),
            "expansion": expansion.to_dict(),
            "retrieval_metrics": retrieval.metrics.to_dict(),
            "approved_candidates": [cand.to_dict() for cand in gate_res.approved],
            "blocked_candidates": [notice.to_dict() for notice in gate_res.blocked],
        }

    def publish_lexicon_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        entries = tuple(
            AliasEntry(
                alias_token=item["alias_token"],
                canonical_token=item["canonical_token"],
                standard=item["standard"],
                category=item["category"],
            )
            for item in payload.get("entries", [])
        )
        self.rewriter.validate_acyclic_rules(entries)
        req = LexiconPublishRequest(
            family=payload.get("family", "ISO_MULTI_STD"),
            version_tag=payload["version_tag"],
            effective_from=payload["effective_from"],
            effective_to=payload["effective_to"],
            author=payload.get("author", "api-operator"),
            entries=entries,
            expected_lock=payload.get("expected_lock"),
        )
        result = self.ledger.publish_version(req, allow_record_conflict=True)
        return result.to_dict()

    def run_dirty_diagnostics(self, sample_dir: str | Path) -> dict[str, Any]:
        sample_root = Path(sample_dir)
        dirty = json.loads((sample_root / "standard_aliases_v2_dirty.json").read_text(encoding="utf-8"))
        overlap_res = self.publish_lexicon_payload(dirty["overlapping_version"])

        cyclic_entries = [
            AliasEntry(
                alias_token=item["alias_token"],
                canonical_token=item["canonical_token"],
                standard=item["standard"],
                category=item["category"],
            )
            for item in dirty["cyclic_rewrite_rules"]
        ]
        cycle_error = ""
        try:
            self.rewriter.validate_acyclic_rules(cyclic_entries)
        except ValueError as exc:
            cycle_error = str(exc)

        conflict_rules = [
            BannedSwapRule(
                source_code=r["source_code"],
                target_code=r["target_code"],
                scene=r["scene"],
                decision=r["decision"],
                max_temp_c=int(r["max_temp_c"]),
                standard=r["standard"],
                reason=r["reason"],
            )
            for r in dirty["conflicting_banned_swaps"]
        ]
        conflict_report = self.gate.import_rules(conflict_rules)
        empty_res = self.search_query(
            raw_query="99999-UNKNOWN-XYZ",
            scene="general_motor",
            required_bore_mm=999.0,
            required_dynamic_kn=500.0,
            query_id="DIRTY-EMPTY",
        )
        emoji_res = self.search_query(
            raw_query="６２０５－２ＲＳＲ／Ｃ３ ⚙️",
            scene="general_motor",
            required_bore_mm=25.0,
            required_dynamic_kn=14.0,
            query_id="DIRTY-EMOJI",
        )
        return {
            "overlap_check": overlap_res,
            "cycle_guard_error": cycle_error,
            "duplicate_key_conflicts": conflict_report.to_dict(),
            "empty_match_response": {
                "status_code": empty_res["status_code"],
                "metrics": empty_res["retrieval_metrics"],
            },
            "offset_alignment_verified": emoji_res["lexed"]["offsets_verified"],
        }

    def state_summary(self, family: str = "ISO_MULTI_STD") -> dict[str, Any]:
        versions = self.ledger.list_versions(family)
        active = self.ledger.get_active_version(family) if versions else None
        return {
            "journal_mode": self.db.journal_mode(),
            "table_counts": self.db.table_counts(),
            "active_lexicon": active.to_dict() if active else None,
            "versions_count": len(versions),
            "cache_diagnostics": self.rewriter.cache_diagnostics(),
            "conflict_count": len(self.gate.list_conflicts()),
        }
