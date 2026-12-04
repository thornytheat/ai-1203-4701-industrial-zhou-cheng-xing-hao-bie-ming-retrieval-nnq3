"""Character-offset-preserving NFKC normalizer and bearing designation lexer (TRAP-45)."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from bearing_alias_search.iso_code_lexer.contracts import (
    CharSpanMapping,
    LexedQuery,
    LexToken,
    TokenRole,
)


SERIES_PATTERN = re.compile(r"^(?:(?:NU|NJ|NUP|NF)\d{3,5}|(?:HR|B)?\d{4,6})[A-Z]{0,2}$")
COMPOUND_SERIES_PATTERN = re.compile(
    r"^(?P<series>(?:(?:NU|NJ|NUP|NF)\d{3,5}|(?:HR|B)?\d{4,6})[A-Z]?)(?P<tail>(?:2RS1|2RSR|2RS|DDU|LLU|2Z|ZZ|ECP|ECJ|EM|TN9|TVP2|ET2X|EAE4|E1|E|C2|CN|C3HT|C3|C4|C5|CM|P4S|P4A|P4|P5|P6|P0|J2|K|M1|M|Q|W33)+)$"
)
TAIL_SPLIT_PATTERN = re.compile(
    r"(2RS1|2RSR|2RS|DDU|LLU|2Z|ZZ|C3HT|ECP|ECJ|TVP2|ET2X|EAE4|TN9|P4S|P4A|W33|EM|E1|J2|M1|C2|CN|C3|C4|C5|CM|P4|P5|P6|P0|E|K|M|Q)"
)
SEPARATOR_CHARS = frozenset({"-", "/", "\\", " ", "\t", "\n", "\r", ",", ";", "|", "_", "·", "—", "–"})


class IsoCodeLexerService:
    """Lexes industrial bearing queries while maintaining exact raw [start, end) offsets."""

    def __init__(self, standards_matrix: dict[str, Any] | None = None) -> None:
        matrix = standards_matrix or {}
        categories = matrix.get("suffix_categories") or {}
        self._seal_set = {item.upper() for item in categories.get("seal", ["2RS", "2RS1", "2RSR", "DDU", "LLU", "2Z", "ZZ"])}
        self._clearance_set = {item.upper() for item in categories.get("clearance", ["C2", "CN", "C3", "C3HT", "C4", "C5", "CM"])}
        self._cage_set = {item.upper() for item in categories.get("cage", ["E", "E1", "EAE4", "ECP", "ECJ", "EM", "M", "M1", "TN9", "TVP2", "ET2X", "J", "J2", "W33"])}
        self._precision_set = {item.upper() for item in categories.get("precision", ["P0", "P6", "P5", "P4", "P4A", "P4S", "ABEC7", "SP", "UP"])}

    def _iter_grapheme_clusters(self, raw_text: str) -> list[tuple[int, int, str]]:
        clusters: list[tuple[int, int, str]] = []
        idx = 0
        length = len(raw_text)
        while idx < length:
            start = idx
            idx += 1
            while idx < length:
                category = unicodedata.category(raw_text[idx])
                if category in {"Mn", "Mc", "Me"} or raw_text[idx] in {"\ufe0f", "\ufe0e", "\u200d"}:
                    idx += 1
                    if raw_text[idx - 1] == "\u200d" and idx < length:
                        idx += 1
                    continue
                break
            clusters.append((start, idx, raw_text[start:idx]))
        return clusters

    def normalize_with_offsets(self, raw_query: str) -> tuple[str, list[CharSpanMapping], list[str]]:
        """Normalize NFKC/fullwidth/combining marks while preserving raw [start, end) intervals (TRAP-45)."""
        norm_chars: list[str] = []
        mappings: list[CharSpanMapping] = []
        dropped: list[str] = []
        clusters = self._iter_grapheme_clusters(raw_query)
        for raw_start, raw_end, cluster in clusters:
            nfkc_val = unicodedata.normalize("NFKC", cluster)
            stripped_marks = "".join(
                ch for ch in unicodedata.normalize("NFD", nfkc_val)
                if unicodedata.category(ch) not in {"Mn", "Me"}
            )
            folded = unicodedata.normalize("NFC", stripped_marks)
            kept_any = False
            for ch in folded:
                if ch in {"\ufe0f", "\ufe0e", "\u200d"}:
                    continue
                cat = unicodedata.category(ch)
                if ch in SEPARATOR_CHARS or ch.isspace():
                    out_ch = " "
                    kept_any = True
                elif ch.isalnum() and ch.isascii():
                    out_ch = ch.upper()
                    kept_any = True
                elif cat.startswith(("L", "N")) and ord(ch) > 127:
                    out_ch = ch
                    kept_any = True
                else:
                    continue
                norm_index = len(norm_chars)
                norm_chars.append(out_ch)
                mappings.append(
                    CharSpanMapping(
                        norm_index=norm_index,
                        norm_char=out_ch,
                        raw_start=raw_start,
                        raw_end=raw_end,
                        raw_slice=cluster,
                    )
                )
            if not kept_any:
                dropped.append(cluster)
        return "".join(norm_chars), mappings, dropped

    def classify_token(self, token_text: str) -> TokenRole:
        upper = token_text.upper()
        if upper in self._seal_set:
            return TokenRole.SEAL
        if upper in self._clearance_set:
            return TokenRole.CLEARANCE
        if upper in self._cage_set:
            return TokenRole.CAGE
        if upper in self._precision_set:
            return TokenRole.PRECISION
        if SERIES_PATTERN.match(upper):
            return TokenRole.SERIES
        if COMPOUND_SERIES_PATTERN.match(upper):
            return TokenRole.SERIES
        if all(ch.isascii() and ch.isalnum() for ch in upper):
            return TokenRole.MODIFIER
        return TokenRole.NOISE

    def _decompose_compound(self, token_text: str) -> tuple[str, ...]:
        match = COMPOUND_SERIES_PATTERN.match(token_text)
        if not match:
            return ()
        series_part = match.group("series")
        tail_part = match.group("tail")
        tail_parts = [part for part in TAIL_SPLIT_PATTERN.findall(tail_part) if part]
        if not tail_parts:
            return (series_part,)
        return tuple([series_part] + tail_parts)

    def _segment_runs(self, norm_text: str) -> list[tuple[int, int, str]]:
        runs: list[tuple[int, int, str]] = []
        idx = 0
        length = len(norm_text)
        while idx < length:
            if norm_text[idx] == " ":
                idx += 1
                continue
            start = idx
            is_ascii_run = norm_text[idx].isascii()
            while idx < length and norm_text[idx] != " " and (norm_text[idx].isascii() == is_ascii_run):
                idx += 1
            runs.append((start, idx, norm_text[start:idx]))
        return runs

    def lex(self, raw_query: str) -> LexedQuery:
        norm_text, mappings, dropped = self.normalize_with_offsets(raw_query)
        runs = self._segment_runs(norm_text)
        tokens: list[LexToken] = []
        base_series = ""
        suffixes: list[str] = []
        for norm_start, norm_end, piece in runs:
            span_slice = mappings[norm_start:norm_end]
            if not span_slice:
                continue
            raw_start = span_slice[0].raw_start
            raw_end = span_slice[-1].raw_end
            raw_segment = raw_query[raw_start:raw_end]
            subtokens = self._decompose_compound(piece) if piece.isascii() else ()
            role = self.classify_token(piece)
            tok = LexToken(
                normalized=piece,
                raw_text=raw_segment,
                start=raw_start,
                end=raw_end,
                role=role,
                subtokens=subtokens,
            )
            tokens.append(tok)
            if subtokens:
                if not base_series:
                    base_series = subtokens[0]
                for sub in subtokens[1:]:
                    if sub not in suffixes:
                        suffixes.append(sub)
            elif role == TokenRole.SERIES and not base_series:
                base_series = piece
            elif role in {TokenRole.SEAL, TokenRole.CLEARANCE, TokenRole.CAGE, TokenRole.PRECISION, TokenRole.MODIFIER}:
                if piece not in suffixes:
                    suffixes.append(piece)
        compact_norm = " ".join(tok.normalized for tok in tokens if tok.role != TokenRole.NOISE)
        return LexedQuery(
            raw_query=raw_query,
            normalized_query=compact_norm,
            tokens=tuple(tokens),
            char_map=tuple(mappings),
            base_series=base_series,
            suffix_tokens=tuple(suffixes),
            dropped_symbols=tuple(dropped),
        )

    def extract_verified_spans(self, raw_query: str) -> list[dict[str, Any]]:
        lexed = self.lex(raw_query)
        spans: list[dict[str, Any]] = []
        for tok in lexed.tokens:
            sliced = raw_query[tok.start : tok.end]
            spans.append(
                {
                    "normalized": tok.normalized,
                    "role": tok.role.value,
                    "start": tok.start,
                    "end": tok.end,
                    "sliced_raw": sliced,
                    "exact_match": sliced == tok.raw_text,
                }
            )
        return spans
