"""Multi-channel bearing inverted index with empty-positive safety (TRAP-43) and batch invariance (TRAP-53)."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

from bearing_alias_search.bearing_inverted.contracts import (
    BatchRetrievalItem,
    BearingCandidateHit,
    BearingSkuRecord,
    EmptySafeMetrics,
    RetrievalOutcome,
    RetrievalSpecRequest,
)
from bearing_alias_search.catalog_db import BearingCatalogDB


TERM_SPLIT_RE = re.compile(r"[A-Z0-9]+")


class BearingInvertedService:
    """Provides BM25 inverted retrieval, masked batch-invariant vector matching, and empty-safe metrics."""

    def __init__(self, db: BearingCatalogDB, scoring_policy: dict[str, Any] | None = None) -> None:
        self._db = db
        policy = scoring_policy or {}
        bm25_cfg = policy.get("bm25") or {}
        self._k1 = float(bm25_cfg.get("k1", 1.4))
        self._b = float(bm25_cfg.get("b", 0.65))
        self._embed_dim = int(policy.get("batch_embedding_dim", 24))
        tol = policy.get("dimension_tolerance_mm") or {}
        self._bore_tol = float(tol.get("bore_mm", 0.05))
        self._catalog: list[BearingSkuRecord] = []
        self._postings: dict[str, dict[str, int]] = {}
        self._doc_lengths: dict[str, int] = {}
        self._doc_vectors: dict[str, tuple[float, ...]] = {}
        self._avg_doc_len: float = 1.0
        self.reload_catalog()

    def ingest_catalog(self, records: list[dict[str, Any]]) -> int:
        with self._db.transaction() as conn:
            for item in records:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO bearing_skus (
                        sku_id, canonical_code, base_series, standard, brand, bearing_type,
                        bore_mm, outer_mm, width_mm, dynamic_load_kn, static_load_kn,
                        max_temp_c, precision_grade, seal, clearance, cage,
                        aliases_json, hist_avg_position, hist_clicks
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["sku_id"],
                        item["canonical_code"],
                        item["base_series"],
                        item["standard"],
                        item["brand"],
                        item["bearing_type"],
                        float(item["bore_mm"]),
                        float(item["outer_mm"]),
                        float(item["width_mm"]),
                        float(item["dynamic_load_kn"]),
                        float(item["static_load_kn"]),
                        int(item["max_temp_c"]),
                        item["precision_grade"],
                        item["seal"],
                        item["clearance"],
                        item["cage"],
                        json.dumps(item.get("aliases", []), ensure_ascii=False),
                        int(item.get("hist_avg_position", 5)),
                        int(item.get("hist_clicks", 10)),
                    ),
                )
        self.reload_catalog()
        return len(self._catalog)

    def _tokenize_doc(self, sku: BearingSkuRecord) -> list[str]:
        raw_parts = [
            sku.canonical_code,
            sku.base_series,
            sku.standard,
            sku.seal,
            sku.clearance,
            sku.cage,
            sku.precision_grade,
            *sku.aliases,
        ]
        terms: list[str] = []
        for part in raw_parts:
            upper = part.upper()
            for match in TERM_SPLIT_RE.findall(upper):
                terms.append(match)
        return terms

    def _hash_token_vector(self, token: str) -> list[float]:
        vec = [0.0] * self._embed_dim
        clean = token.upper()
        grams = [clean[idx : idx + 3] for idx in range(max(1, len(clean) - 2))]
        for gram in grams:
            digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
            bucket = int.from_bytes(digest[:4], "big") % self._embed_dim
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            vec[bucket] += sign
        return vec

    def encode_batch_masked(self, token_sequences: list[tuple[str, ...]]) -> list[tuple[float, ...]]:
        """Encode variable-length token batches with strict per-row valid masks so batch=1 == batch=N (TRAP-53)."""
        if not token_sequences:
            return []
        max_len = max((len(seq) for seq in token_sequences), default=0)
        if max_len == 0:
            return [tuple([0.0] * self._embed_dim) for _ in token_sequences]
        padded_batch: list[list[str]] = []
        valid_masks: list[list[int]] = []
        for seq in token_sequences:
            pad_count = max_len - len(seq)
            padded_batch.append(list(seq) + ["<PAD>"] * pad_count)
            valid_masks.append([1] * len(seq) + [0] * pad_count)

        encoded_rows: list[tuple[float, ...]] = []
        for padded_tokens, mask in zip(padded_batch, valid_masks):
            accum = [0.0] * self._embed_dim
            valid_count = 0
            for token, is_valid in zip(padded_tokens, mask):
                if is_valid == 0:
                    continue
                valid_count += 1
                tok_vec = self._hash_token_vector(token)
                for dim_idx in range(self._embed_dim):
                    accum[dim_idx] += tok_vec[dim_idx]
            if valid_count > 0:
                inv_count = 1.0 / float(valid_count)
                accum = [val * inv_count for val in accum]
            row_norm = math.sqrt(sum(val * val for val in accum))
            if row_norm > 1e-12:
                accum = [val / row_norm for val in accum]
            encoded_rows.append(tuple(accum))
        return encoded_rows

    def reload_catalog(self) -> None:
        with self._db.transaction() as conn:
            rows = conn.execute("SELECT * FROM bearing_skus ORDER BY sku_id ASC").fetchall()
        self._catalog = [
            BearingSkuRecord(
                sku_id=row["sku_id"],
                canonical_code=row["canonical_code"],
                base_series=row["base_series"],
                standard=row["standard"],
                brand=row["brand"],
                bearing_type=row["bearing_type"],
                bore_mm=float(row["bore_mm"]),
                outer_mm=float(row["outer_mm"]),
                width_mm=float(row["width_mm"]),
                dynamic_load_kn=float(row["dynamic_load_kn"]),
                static_load_kn=float(row["static_load_kn"]),
                max_temp_c=int(row["max_temp_c"]),
                precision_grade=row["precision_grade"],
                seal=row["seal"],
                clearance=row["clearance"],
                cage=row["cage"],
                aliases=tuple(json.loads(row["aliases_json"])),
                hist_avg_position=int(row["hist_avg_position"]),
                hist_clicks=int(row["hist_clicks"]),
            )
            for row in rows
        ]
        self._postings.clear()
        self._doc_lengths.clear()
        self._doc_vectors.clear()
        total_len = 0
        doc_token_lists: list[tuple[str, ...]] = []
        for sku in self._catalog:
            terms = self._tokenize_doc(sku)
            self._doc_lengths[sku.sku_id] = len(terms)
            total_len += len(terms)
            for term in terms:
                bucket = self._postings.setdefault(term, {})
                bucket[sku.sku_id] = bucket.get(sku.sku_id, 0) + 1
            doc_token_lists.append(tuple(sorted(set(terms))))
        self._avg_doc_len = (total_len / len(self._catalog)) if self._catalog else 1.0
        doc_vecs = self.encode_batch_masked(doc_token_lists)
        for sku, vec in zip(self._catalog, doc_vecs):
            self._doc_vectors[sku.sku_id] = vec

    def _compute_bm25(self, query_terms: list[str], sku_id: str) -> tuple[float, list[str]]:
        num_docs = len(self._catalog)
        if num_docs == 0 or not query_terms:
            return 0.0, []
        doc_len = self._doc_lengths.get(sku_id, 0)
        score = 0.0
        matched: list[str] = []
        for term in query_terms:
            postings = self._postings.get(term)
            if not postings or sku_id not in postings:
                continue
            df = len(postings)
            tf = postings[sku_id]
            idf = math.log(1.0 + (num_docs - df + 0.5) / (df + 0.5))
            denom = tf + self._k1 * (1.0 - self._b + self._b * (doc_len / max(self._avg_doc_len, 1e-9)))
            score += idf * ((tf * (self._k1 + 1.0)) / max(denom, 1e-9))
            matched.append(term)
        return score, matched

    def _compute_dimension_fit(self, req: RetrievalSpecRequest, sku: BearingSkuRecord) -> float:
        score = 0.0
        checks = 0
        if req.required_bore_mm is not None and req.required_bore_mm > 0:
            checks += 1
            diff = abs(sku.bore_mm - req.required_bore_mm)
            if diff <= self._bore_tol:
                score += 1.0
            else:
                score += max(0.0, 1.0 - diff / max(req.required_bore_mm, 1.0))
        if req.required_dynamic_kn is not None and req.required_dynamic_kn > 0:
            checks += 1
            if sku.dynamic_load_kn >= req.required_dynamic_kn:
                ratio = min(sku.dynamic_load_kn / req.required_dynamic_kn, 2.0)
                score += 1.0 - 0.1 * (ratio - 1.0)
            else:
                score += max(0.0, sku.dynamic_load_kn / req.required_dynamic_kn * 0.6)
        return (score / checks) if checks > 0 else 0.5

    def evaluate_empty_safe_metrics(
        self,
        predicted_ids: list[str],
        relevant_ids: set[str],
        k: int = 5,
    ) -> EmptySafeMetrics:
        """Evaluate PR-AUC, macro/micro F1, and NDCG@k with zero-division guards for empty positives (TRAP-43)."""
        if not relevant_ids:
            status = "EMPTY_MATCH_SET" if not predicted_ids else "EMPTY_POSITIVE_BUCKET"
            return EmptySafeMetrics(
                status_code=status,
                pr_auc=0.0,
                macro_f1=0.0,
                micro_f1=0.0,
                ndcg_at_k=0.0,
                empty_positive_bucket=True,
                empty_query_count=1,
            )
        if not predicted_ids:
            return EmptySafeMetrics(
                status_code="EMPTY_MATCH_SET",
                pr_auc=0.0,
                macro_f1=0.0,
                micro_f1=0.0,
                ndcg_at_k=0.0,
                empty_positive_bucket=False,
                empty_query_count=1,
            )
        unique_preds = list(dict.fromkeys(predicted_ids))
        top_preds = unique_preds[:k]
        tp = sum(1 for item in top_preds if item in relevant_ids)
        fp = len(top_preds) - tp
        fn = len(relevant_ids) - tp
        precision = tp / max(tp + fp, 1)
        recall = tp / max(tp + fn, 1)
        f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

        dcg = 0.0
        for rank_idx, item in enumerate(top_preds, start=1):
            if item in relevant_ids:
                dcg += 1.0 / math.log2(rank_idx + 1.0)
        ideal_hits = min(len(relevant_ids), k)
        idcg = sum(1.0 / math.log2(idx + 1.0) for idx in range(1, ideal_hits + 1))
        ndcg = dcg / idcg if idcg > 0 else 0.0

        ap_sum = 0.0
        hit_so_far = 0
        for rank_idx, item in enumerate(top_preds, start=1):
            if item in relevant_ids:
                hit_so_far += 1
                ap_sum += hit_so_far / float(rank_idx)
        pr_auc = ap_sum / float(len(relevant_ids))
        return EmptySafeMetrics(
            status_code="OK",
            pr_auc=pr_auc,
            macro_f1=f1,
            micro_f1=f1,
            ndcg_at_k=ndcg,
            empty_positive_bucket=False,
            empty_query_count=0,
        )

    def retrieve_batch(self, requests: list[RetrievalSpecRequest]) -> list[BatchRetrievalItem]:
        """Execute masked batch retrieval guaranteeing strict equivalence with single-item retrieval (TRAP-53)."""
        if not requests:
            return []
        token_seqs = [tuple(t.upper() for t in req.expanded_tokens if t) for req in requests]
        query_vecs = self.encode_batch_masked(token_seqs)
        results: list[BatchRetrievalItem] = []
        for req, q_vec in zip(requests, query_vecs):
            query_terms = sorted(set(t.upper() for t in req.expanded_tokens if t))
            hits: list[BearingCandidateHit] = []
            for sku in self._catalog:
                bm25_val, matched_terms = self._compute_bm25(query_terms, sku.sku_id)
                series_match = bool(req.canonical_series and sku.base_series.upper() == req.canonical_series.upper())
                dim_fit = self._compute_dimension_fit(req, sku)
                if bm25_val <= 0.0 and not series_match:
                    continue
                if req.required_bore_mm is not None and abs(sku.bore_mm - req.required_bore_mm) > 25.0 and not series_match:
                    continue
                doc_vec = self._doc_vectors.get(sku.sku_id, tuple([0.0] * self._embed_dim))
                cosine = sum(a * b for a, b in zip(q_vec, doc_vec))
                hits.append(
                    BearingCandidateHit(
                        sku=sku,
                        bm25_score=bm25_val + (1.5 if series_match else 0.0),
                        vector_cosine=max(0.0, cosine),
                        dimension_fit=dim_fit,
                        matched_terms=tuple(sorted(set(matched_terms))),
                    )
                )
            hits.sort(key=lambda h: (-h.bm25_score, -h.vector_cosine, h.sku.sku_id))
            trimmed = tuple(hits[: req.top_k])
            status = "OK" if trimmed else "EMPTY_MATCH_SET"
            inferred_relevant = {
                h.sku.sku_id for h in trimmed if req.canonical_series and h.sku.base_series.upper() == req.canonical_series.upper()
            }
            metrics = self.evaluate_empty_safe_metrics(
                [h.sku.sku_id for h in trimmed],
                inferred_relevant,
                k=req.top_k,
            )
            vec_norm = math.sqrt(sum(v * v for v in q_vec))
            results.append(
                BatchRetrievalItem(
                    query_id=req.query_id,
                    outcome=RetrievalOutcome(
                        query_id=req.query_id,
                        status_code=status,
                        hits=trimmed,
                        metrics=metrics,
                        query_vector_norm=vec_norm,
                    ),
                )
            )
        return results

    def retrieve(self, request: RetrievalSpecRequest) -> RetrievalOutcome:
        return self.retrieve_batch([request])[0].outcome
