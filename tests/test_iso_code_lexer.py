"""Unit tests for iso_code_lexer including TRAP-45 offset alignment."""

from __future__ import annotations

import unittest

from bearing_alias_search.iso_code_lexer.contracts import TokenRole
from bearing_alias_search.iso_code_lexer.service import IsoCodeLexerService


class TestIsoCodeLexer(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = IsoCodeLexerService()

    def test_standard_dash_and_slash_designation(self) -> None:
        lexed = self.lexer.lex("6205-2RS1/C3")
        self.assertEqual(lexed.base_series, "6205")
        self.assertEqual(lexed.suffix_tokens, ("2RS1", "C3"))
        self.assertTrue(lexed.verify_all_offsets())

    def test_compound_concatenated_designation_splits_subtokens(self) -> None:
        lexed = self.lexer.lex("6205DDUCM")
        self.assertEqual(lexed.base_series, "6205")
        self.assertIn("DDU", lexed.suffix_tokens)
        self.assertIn("CM", lexed.suffix_tokens)
        self.assertEqual(lexed.tokens[0].raw_text, "6205DDUCM")

    def test_trap45_fullwidth_emoji_and_combining_marks_offset_alignment(self) -> None:
        """TRAP-45: NFKC fullwidth + Emoji + NFD combining accent must preserve exact raw [start, end) slices."""
        raw = "⚙️ ６２０５－２ＲＳＲ／Ｃ３  e\u0301quiv 高温"
        lexed = self.lexer.lex(raw)
        self.assertTrue(lexed.verify_all_offsets())
        self.assertEqual(lexed.base_series, "6205")
        self.assertIn("2RSR", lexed.suffix_tokens)
        self.assertIn("C3", lexed.suffix_tokens)
        spans = self.lexer.extract_verified_spans(raw)
        self.assertGreaterEqual(len(spans), 4)
        for span in spans:
            self.assertTrue(span["exact_match"])
            self.assertEqual(raw[span["start"] : span["end"]], span["sliced_raw"])
        accent_tok = [tok for tok in lexed.tokens if tok.normalized == "EQUIV"][0]
        self.assertEqual(raw[accent_tok.start : accent_tok.end], "e\u0301quiv")

    def test_token_role_classification(self) -> None:
        self.assertEqual(self.lexer.classify_token("NU208"), TokenRole.SERIES)
        self.assertEqual(self.lexer.classify_token("2RSR"), TokenRole.SEAL)
        self.assertEqual(self.lexer.classify_token("C3"), TokenRole.CLEARANCE)
        self.assertEqual(self.lexer.classify_token("TVP2"), TokenRole.CAGE)
        self.assertEqual(self.lexer.classify_token("P4"), TokenRole.PRECISION)
        self.assertEqual(self.lexer.classify_token("主轴"), TokenRole.NOISE)

    def test_empty_and_symbol_only_query(self) -> None:
        lexed = self.lexer.lex("⚙️ / ---  ")
        self.assertEqual(lexed.tokens, ())
        self.assertEqual(lexed.base_series, "")
        self.assertTrue(lexed.verify_all_offsets())
        self.assertGreaterEqual(len(lexed.dropped_symbols), 1)

    def test_cjk_and_ascii_boundary_separation(self) -> None:
        raw = "备件NU208E-TVP2-C3窑炉"
        lexed = self.lexer.lex(raw)
        self.assertTrue(lexed.verify_all_offsets())
        self.assertEqual(lexed.base_series, "NU208")
        self.assertIn("TVP2", lexed.suffix_tokens)
        self.assertIn("C3", lexed.suffix_tokens)
