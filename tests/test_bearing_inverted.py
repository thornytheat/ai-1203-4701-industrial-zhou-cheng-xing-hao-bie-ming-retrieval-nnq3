"""Unit tests for bearing_inverted covering TRAP-43 empty-positive safety and TRAP-53 batch invariance."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bearing_alias_search.bearing_inverted.contracts import RetrievalSpecRequest
from bearing_alias_search.bearing_inverted.service import BearingInvertedService
from bearing_alias_search.catalog_db import BearingCatalogDB


SAMPLE_CATALOG = Path(__file__).resolve().parents[1] / "sample_data" / "bearing_catalog.json"


class TestBearingInverted(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BearingCatalogDB(Path(self._tmp.name) / "inverted.sqlite3")
        self.service = BearingInvertedService(self.db)
        rows = json.loads(SAMPLE_CATALOG.read_text(encoding="utf-8"))
        self.service.ingest_catalog(rows)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_retrieve_6205_candidates_by_expanded_tokens(self) -> None:
        out = self.service.retrieve(
            RetrievalSpecRequest(
                query_id="Q1",
                expanded_tokens=("6205", "2RS1", "C3"),
                canonical_series="6205",
                required_bore_mm=25.0,
                required_dynamic_kn=14.0,
            )
        )
        self.assertEqual(out.status_code, "OK")
        self.assertGreaterEqual(len(out.hits), 2)
        self.assertEqual(out.hits[0].sku.sku_id, "BRG-6205-2RS1-C3")

    def test_trap43_empty_match_query_returns_safe_status_without_zero_division(self) -> None:
        """TRAP-43: Unmatched query returns EMPTY_MATCH_SET and zeroed metrics without ZeroDivisionError."""
        out = self.service.retrieve(
            RetrievalSpecRequest(
                query_id="Q-EMPTY",
                expanded_tokens=("99999", "UNKNOWNXYZ"),
                canonical_series="99999",
                required_bore_mm=999.0,
            )
        )
        self.assertEqual(out.status_code, "EMPTY_MATCH_SET")
        self.assertEqual(len(out.hits), 0)
        self.assertTrue(out.metrics.empty_positive_bucket)
        self.assertEqual(out.metrics.empty_query_count, 1)
        self.assertEqual(out.metrics.pr_auc, 0.0)
        self.assertEqual(out.metrics.ndcg_at_k, 0.0)

    def test_trap43_all_negative_bucket_metrics_safe(self) -> None:
        metrics = self.service.evaluate_empty_safe_metrics(["BRG-6205-2RS1-C3"], set(), k=5)
        self.assertEqual(metrics.status_code, "EMPTY_POSITIVE_BUCKET")
        self.assertTrue(metrics.empty_positive_bucket)
        self.assertEqual(metrics.macro_f1, 0.0)
        self.assertEqual(metrics.micro_f1, 0.0)

    def test_trap53_batch1_vs_batch8_mixed_length_exact_equivalence(self) -> None:
        """TRAP-53: Single-item retrieval and mixed-length batch=8 retrieval must match within < 1e-6."""
        requests = [
            RetrievalSpecRequest("B0", ("6205",), "6205", 25.0, 14.0),
            RetrievalSpecRequest("B1", ("6205", "2RS1", "C3", "DIN", "ISO", "2RSR", "DDU", "CM"), "6205", 25.0, 14.0),
            RetrievalSpecRequest("B2", ("NU208", "ECP", "C3"), "NU208", 40.0, 54.0),
            RetrievalSpecRequest("B3", ("NU208", "EM", "C3", "M1", "ISO", "HT"), "NU208", 40.0, 55.0),
            RetrievalSpecRequest("B4", ("22212", "E"), "22212", 60.0, 150.0),
            RetrievalSpecRequest("B5", ("7010C", "P4", "36110", "SPINDLE"), "7010", 50.0, 26.0),
            RetrievalSpecRequest("B6", ("30207", "J2", "Q"), "30207", 35.0, 50.0),
            RetrievalSpecRequest("B7", ("6310", "2Z", "C4", "ZZ", "80310"), "6310", 50.0, 60.0),
        ]
        singles = [self.service.retrieve(req) for req in requests]
        batched = [item.outcome for item in self.service.retrieve_batch(requests)]
        self.assertEqual(len(singles), 8)
        for single_out, batch_out in zip(singles, batched):
            self.assertAlmostEqual(single_out.query_vector_norm, batch_out.query_vector_norm, places=9)
            self.assertEqual([h.sku.sku_id for h in single_out.hits], [h.sku.sku_id for h in batch_out.hits])
            for sh, bh in zip(single_out.hits, batch_out.hits):
                self.assertLess(abs(sh.vector_cosine - bh.vector_cosine), 1e-6)
                self.assertLess(abs(sh.bm25_score - bh.bm25_score), 1e-6)

    def test_encode_batch_masked_ignores_padding_tokens(self) -> None:
        solo = self.service.encode_batch_masked([("6205", "C3")])[0]
        mixed = self.service.encode_batch_masked(
            [("6205", "C3"), ("NU208", "EM", "C3", "EXTRA1", "EXTRA2", "EXTRA3", "EXTRA4")]
        )[0]
        for a, b in zip(solo, mixed):
            self.assertLess(abs(a - b), 1e-9)

    def test_dimension_fit_penalizes_wrong_bore_diameter(self) -> None:
        req = RetrievalSpecRequest("Q-DIM", ("6205", "C3"), "6205", required_bore_mm=25.0, required_dynamic_kn=14.0)
        out = self.service.retrieve(req)
        sku_6205 = [h for h in out.hits if h.sku.base_series == "6205"][0]
        self.assertGreater(sku_6205.dimension_fit, 0.9)
