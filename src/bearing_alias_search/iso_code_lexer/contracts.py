"""Data contracts for industrial bearing model lexical segmentation and offset tracking."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class TokenRole(str, Enum):
    SERIES = "series"
    SEAL = "seal"
    CLEARANCE = "clearance"
    CAGE = "cage"
    PRECISION = "precision"
    MODIFIER = "modifier"
    NOISE = "noise"


@dataclass(frozen=True)
class CharSpanMapping:
    norm_index: int
    norm_char: str
    raw_start: int
    raw_end: int
    raw_slice: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "norm_index": self.norm_index,
            "norm_char": self.norm_char,
            "raw_start": self.raw_start,
            "raw_end": self.raw_end,
            "raw_slice": self.raw_slice,
        }


@dataclass(frozen=True)
class LexToken:
    normalized: str
    raw_text: str
    start: int
    end: int
    role: TokenRole
    subtokens: tuple[str, ...] = field(default_factory=tuple)

    def matches_raw(self, original_query: str) -> bool:
        return original_query[self.start : self.end] == self.raw_text

    def to_dict(self) -> dict[str, Any]:
        return {
            "normalized": self.normalized,
            "raw_text": self.raw_text,
            "start": self.start,
            "end": self.end,
            "role": self.role.value,
            "subtokens": list(self.subtokens),
        }


@dataclass(frozen=True)
class LexedQuery:
    raw_query: str
    normalized_query: str
    tokens: tuple[LexToken, ...]
    char_map: tuple[CharSpanMapping, ...]
    base_series: str
    suffix_tokens: tuple[str, ...]
    dropped_symbols: tuple[str, ...] = field(default_factory=tuple)

    def verify_all_offsets(self) -> bool:
        for tok in self.tokens:
            if tok.start < 0 or tok.end > len(self.raw_query) or tok.start >= tok.end:
                return False
            if not tok.matches_raw(self.raw_query):
                return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "normalized_query": self.normalized_query,
            "base_series": self.base_series,
            "suffix_tokens": list(self.suffix_tokens),
            "dropped_symbols": list(self.dropped_symbols),
            "offsets_verified": self.verify_all_offsets(),
            "tokens": [tok.to_dict() for tok in self.tokens],
        }
