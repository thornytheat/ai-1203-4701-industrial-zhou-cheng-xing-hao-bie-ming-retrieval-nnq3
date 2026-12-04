"""Multi-channel bearing inverted retrieval with empty-match safety and batch invariance."""

from bearing_alias_search.bearing_inverted.contracts import (
    BatchRetrievalItem,
    BearingCandidateHit,
    BearingSkuRecord,
    EmptySafeMetrics,
    RetrievalOutcome,
    RetrievalSpecRequest,
)
from bearing_alias_search.bearing_inverted.service import BearingInvertedService

__all__ = [
    "BatchRetrievalItem",
    "BearingCandidateHit",
    "BearingInvertedService",
    "BearingSkuRecord",
    "EmptySafeMetrics",
    "RetrievalOutcome",
    "RetrievalSpecRequest",
]
