"""Unit tests for load_compat_scorer covering TRAP-50 scale invariance and IPS debiasing."""

from __future__ import annotations

import unittest

from bearing_alias_search.bearing_inverted.contracts import BearingCandidateHit, BearingSkuRecord
from bearing_alias_search.load_compat_scorer.service import LoadCompatScorerService


def _make_sku(sku_id: str, dynamic_kn: float, pos: int, clicks: int) -> BearingSkuRecord:
    return BearingSkuRecord(
        sku_id=sku_id,
        canonical_code=sku_id,
        base_series="6205",
        standard="ISO",
        brand="TEST",
        bearing_type="deep_groove_ball",
        bore_mm=25.0,
        outer_mm=52.0,
        width_mm=15.0,
        dynamic_load_kn=dynamic_kn,
        static_load_kn=8.0,
        max_temp_c=180,
        precision_grade="P6",
        seal="2Z",
        clearance="C3",
        cage="M",
        aliases=(),
        hist_avg_position=pos,
        hist_clicks=clicks,
    )


class TestLoadCompatScorer(unittest.TestCase):
    def setUp(self) -> None:
        self.scorer = LoadCompatScorerService()
        self.hits = [
            BearingCandidateHit(_make_sku("HEAD-LOWLOAD", 13.0, pos=1, clicks=220), bm25_score=14.2, vector_cosine=0.60, dimension_fit=0.80),
            BearingCandidateHit(_make_sku("TAIL-HIGHQUAL", 16.5, pos=9, clicks=210), bm25_score=13.9, vector_cosine=0.85, dimension_fit=0.95),
            BearingCandidateHit(_make_sku("MID-AVG", 14.5, pos=4, clicks=120), bm25_score=10.5, vector_cosine=0.70, dimension_fit=0.85),
        ]

    def test_trap50_multiplying_channel_scale_preserves_fused_ranking(self) -> None:
        """TRAP-50: Scaling BM25 by 100x must not alter rank order or fused scores under RRF+quantile."""
        baseline = self.scorer.score_candidates(self.hits, required_dynamic_kn=14.0, enable_ips=True)
        scaled = self.scorer.score_candidates(
            self.hits,
            required_dynamic_kn=14.0,
            enable_ips=True,
            channel_scale_overrides={"lexical_bm25": 100.0, "load_cosine": 0.01},
        )
        self.assertEqual([c.sku.sku_id for c in baseline.candidates], [c.sku.sku_id for c in scaled.candidates])
        for left, right in zip(baseline.candidates, scaled.candidates):
            self.assertAlmostEqual(left.fused_score, right.fused_score, places=9)
            self.assertAlmostEqual(left.debiased_score, right.debiased_score, places=9)

    def test_trap50_ips_boosts_tail_high_quality_candidate_against_position_bias(self) -> None:
        """TRAP-50: IPS inverse-propensity correction must increase score advantage of deep-position quality item."""
        tied_hits = [
            BearingCandidateHit(_make_sku("TOP-SLOT", 15.0, pos=1, clicks=180), bm25_score=12.0, vector_cosine=0.80, dimension_fit=0.90),
            BearingCandidateHit(_make_sku("TAIL-SLOT", 15.0, pos=8, clicks=180), bm25_score=12.0, vector_cosine=0.80, dimension_fit=0.90),
        ]
        no_ips = self.scorer.score_candidates(tied_hits, required_dynamic_kn=14.0, enable_ips=False)
        with_ips = self.scorer.score_candidates(tied_hits, required_dynamic_kn=14.0, enable_ips=True)
        self.assertAlmostEqual(no_ips.candidates[0].debiased_score, no_ips.candidates[1].debiased_score, places=9)
        self.assertEqual(with_ips.candidates[0].sku.sku_id, "TAIL-SLOT")
        self.assertGreater(with_ips.candidates[0].debiased_score, with_ips.candidates[1].debiased_score)

    def test_empty_hits_returns_empty_summary(self) -> None:
        res = self.scorer.score_candidates([])
        self.assertEqual(res.candidates, ())
        self.assertTrue(res.scale_invariant)

    def test_single_hit_quantile_is_unity(self) -> None:
        res = self.scorer.score_candidates([self.hits[0]])
        self.assertEqual(len(res.candidates), 1)
        self.assertEqual(res.candidates[0].breakdown.lexical_quantile, 1.0)

    def test_ips_propensity_clips_extreme_positions(self) -> None:
        prop_1, w_1 = self.scorer.compute_ips_propensity(1)
        prop_99, w_99 = self.scorer.compute_ips_propensity(99)
        self.assertEqual(prop_1, 1.0)
        self.assertEqual(w_1, 1.0)
        self.assertGreaterEqual(prop_99, 0.12)
        self.assertLessEqual(w_99, 3.2)

    def test_non_positive_scale_override_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.scorer.score_candidates(self.hits, channel_scale_overrides={"lexical_bm25": 0.0})
