"""Scale-invariant quantile + RRF fusion with IPS position-bias debiasing (TRAP-50)."""

from __future__ import annotations

import math
from typing import Any

from bearing_alias_search.bearing_inverted.contracts import BearingCandidateHit
from bearing_alias_search.load_compat_scorer.contracts import (
    ChannelScoreBreakdown,
    ScoredBearingCandidate,
    ScoringSummary,
)


class LoadCompatScorerService:
    """Fuses heterogeneous BM25, load cosine, and dimension scores via scale-invariant ranks and IPS debiasing."""

    def __init__(self, scoring_policy: dict[str, Any] | None = None) -> None:
        policy = scoring_policy or {}
        self._rrf_k = int(policy.get("rrf_k", 30))
        weights = policy.get("channel_weights") or {}
        raw_w_lex = float(weights.get("lexical_bm25", 0.45))
        raw_w_load = float(weights.get("load_cosine", 0.35))
        raw_w_dim = float(weights.get("dimension_fit", 0.20))
        total_w = max(raw_w_lex + raw_w_load + raw_w_dim, 1e-9)
        self._w_lex = raw_w_lex / total_w
        self._w_load = raw_w_load / total_w
        self._w_dim = raw_w_dim / total_w

        ips = policy.get("ips_propensity") or {}
        self._ips_decay = float(ips.get("decay_power", 0.72))
        self._ips_min_prop = float(ips.get("min_propensity", 0.12))
        self._ips_cap = float(ips.get("max_boost_cap", 3.2))

        qcfg = policy.get("quantile_calibration") or {}
        self._blend_rrf = float(qcfg.get("blend_rrf_weight", 0.65))
        self._blend_q = float(qcfg.get("blend_quantile_weight", 0.35))

    def _rank_and_quantile(self, scored_pairs: list[tuple[str, float]]) -> tuple[dict[str, int], dict[str, float]]:
        """Compute scale-invariant ordinal ranks and percentile quantiles (TRAP-50)."""
        if not scored_pairs:
            return {}, {}
        ordered = sorted(scored_pairs, key=lambda pair: (-pair[1], pair[0]))
        count = len(ordered)
        ranks: dict[str, int] = {}
        quantiles: dict[str, float] = {}
        idx = 0
        while idx < count:
            val = ordered[idx][1]
            end = idx + 1
            while end < count and abs(ordered[end][1] - val) <= 1e-12 * max(1.0, abs(val)):
                end += 1
            avg_rank = (idx + 1 + end) / 2.0
            discrete_rank = idx + 1
            for pos in range(idx, end):
                sku_id = ordered[pos][0]
                ranks[sku_id] = discrete_rank
                if count == 1:
                    quantiles[sku_id] = 1.0
                else:
                    quantiles[sku_id] = max(0.0, min(1.0, 1.0 - (avg_rank - 1.0) / float(count - 1)))
            idx = end
        return ranks, quantiles

    def compute_ips_propensity(self, hist_avg_position: int) -> tuple[float, float]:
        """Estimate historical exposure propensity and clipped IPS weight for position debiasing (TRAP-50)."""
        pos = max(1, int(hist_avg_position))
        raw_prop = 1.0 / (float(pos) ** self._ips_decay)
        propensity = max(self._ips_min_prop, min(1.0, raw_prop))
        raw_weight = 1.0 / propensity
        clipped_weight = min(self._ips_cap, raw_weight)
        return propensity, clipped_weight

    def _compute_load_channel(self, hit: BearingCandidateHit, required_dynamic_kn: float | None) -> float:
        base_cos = max(0.0, hit.vector_cosine)
        if required_dynamic_kn is None or required_dynamic_kn <= 0:
            load_factor = math.log1p(hit.sku.dynamic_load_kn) / 10.0
        else:
            margin = hit.sku.dynamic_load_kn / required_dynamic_kn
            if margin >= 1.0:
                load_factor = min(1.0, 0.85 + 0.15 * min(margin - 1.0, 1.0))
            else:
                load_factor = max(0.0, 0.7 * margin)
        return 0.55 * base_cos + 0.45 * load_factor

    def score_candidates(
        self,
        hits: tuple[BearingCandidateHit, ...] | list[BearingCandidateHit],
        required_dynamic_kn: float | None = None,
        enable_ips: bool = True,
        channel_scale_overrides: dict[str, float] | None = None,
    ) -> ScoringSummary:
        """Fuse BM25, load compatibility, and dimension fit using scale-invariant RRF+quantile and IPS (TRAP-50)."""
        if not hits:
            return ScoringSummary(candidates=(), rrf_k=self._rrf_k, scale_invariant=True, ips_applied=enable_ips)
        scales = channel_scale_overrides or {}
        lex_scale = float(scales.get("lexical_bm25", 1.0))
        load_scale = float(scales.get("load_cosine", 1.0))
        dim_scale = float(scales.get("dimension_fit", 1.0))
        if lex_scale <= 0 or load_scale <= 0 or dim_scale <= 0:
            raise ValueError("Channel scale multipliers must be strictly positive")

        lex_pairs = [(h.sku.sku_id, h.bm25_score * lex_scale) for h in hits]
        load_pairs = [(h.sku.sku_id, self._compute_load_channel(h, required_dynamic_kn) * load_scale) for h in hits]
        dim_pairs = [(h.sku.sku_id, h.dimension_fit * dim_scale) for h in hits]

        lex_ranks, lex_q = self._rank_and_quantile(lex_pairs)
        load_ranks, load_q = self._rank_and_quantile(load_pairs)
        dim_ranks, dim_q = self._rank_and_quantile(dim_pairs)

        max_rrf = 1.0 / float(self._rrf_k + 1)
        scored: list[ScoredBearingCandidate] = []
        for hit in hits:
            sid = hit.sku.sku_id
            r_lex = lex_ranks[sid]
            r_load = load_ranks[sid]
            r_dim = dim_ranks[sid]
            rrf_raw = (
                self._w_lex / float(self._rrf_k + r_lex)
                + self._w_load / float(self._rrf_k + r_load)
                + self._w_dim / float(self._rrf_k + r_dim)
            )
            rrf_norm = rrf_raw / max_rrf
            q_blend = self._w_lex * lex_q[sid] + self._w_load * load_q[sid] + self._w_dim * dim_q[sid]
            fused = self._blend_rrf * rrf_norm + self._blend_q * q_blend

            propensity, ips_w = self.compute_ips_propensity(hit.sku.hist_avg_position)
            if enable_ips:
                click_quality = math.log1p(max(0, hit.sku.hist_clicks)) / 8.0
                ips_bonus = 0.08 * math.log1p(ips_w * click_quality)
                debiased = fused + ips_bonus
            else:
                debiased = fused

            scored.append(
                ScoredBearingCandidate(
                    sku=hit.sku,
                    fused_score=fused,
                    debiased_score=debiased,
                    breakdown=ChannelScoreBreakdown(
                        lexical_rank=r_lex,
                        load_rank=r_load,
                        dimension_rank=r_dim,
                        lexical_quantile=lex_q[sid],
                        load_quantile=load_q[sid],
                        dimension_quantile=dim_q[sid],
                        rrf_component=rrf_norm,
                        quantile_component=q_blend,
                        ips_propensity=propensity,
                        ips_weight=ips_w,
                    ),
                    matched_terms=hit.matched_terms,
                )
            )
        scored.sort(key=lambda item: (-item.debiased_score, -item.fused_score, item.sku.sku_id))
        return ScoringSummary(
            candidates=tuple(scored),
            rrf_k=self._rrf_k,
            scale_invariant=True,
            ips_applied=enable_ips,
        )
