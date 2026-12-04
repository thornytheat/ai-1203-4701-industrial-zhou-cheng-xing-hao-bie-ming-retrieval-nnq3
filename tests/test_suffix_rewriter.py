"""Unit tests for suffix_rewriter including TRAP-54 cycle detection and cache invalidation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bearing_alias_search.catalog_db import BearingCatalogDB
from bearing_alias_search.iso_code_lexer.service import IsoCodeLexerService
from bearing_alias_search.suffix_rewriter.contracts import RewriteCycleError
from bearing_alias_search.suffix_rewriter.service import SuffixRewriterService
from bearing_alias_search.synonym_ledger.contracts import AliasEntry, LexiconPublishRequest
from bearing_alias_search.synonym_ledger.service import SynonymLedgerService


class TestSuffixRewriter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BearingCatalogDB(Path(self._tmp.name) / "rewriter.sqlite3")
        self.ledger = SynonymLedgerService(self.db)
        self.lexer = IsoCodeLexerService()
        self.ledger.publish_version(
            LexiconPublishRequest(
                family="ISO_MULTI_STD",
                version_tag="lex-2026.01",
                effective_from="2026-01-01T00:00:00Z",
                effective_to="2026-07-01T00:00:00Z",
                author="standards",
                entries=(
                    AliasEntry("2RSR", "2RS1", "DIN", "seal"),
                    AliasEntry("TVP2", "ECP", "DIN", "cage"),
                    AliasEntry("180205", "6205-2RS1", "GB", "series"),
                ),
                expected_lock=0,
            )
        )
        self.rewriter = SuffixRewriterService(
            ledger=self.ledger,
            code_version="bas-2026.12.1",
            config_hash="cfg-hash-v1",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rewrite_din_suffixes_and_gb_series(self) -> None:
        lexed = self.lexer.lex("180205/C3")
        exp = self.rewriter.rewrite(lexed)
        self.assertEqual(exp.canonical_series, "6205")
        self.assertIn("2RS1", exp.expanded_tokens)
        self.assertIn("C3", exp.expanded_tokens)
        self.assertFalse(exp.cache_hit)

    def test_cache_hit_when_upstream_version_and_config_unchanged(self) -> None:
        lexed = self.lexer.lex("6205-2RSR/C3")
        first = self.rewriter.rewrite(lexed)
        second = self.rewriter.rewrite(lexed)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(first.cache_fingerprint, second.cache_fingerprint)

    def test_trap54_lexicon_update_invalidates_stale_rewrite_cache(self) -> None:
        """TRAP-54: Publishing a new lexicon version must invalidate cache and recompute rewrite output."""
        lexed = self.lexer.lex("6205-2RSR/C3")
        before = self.rewriter.rewrite(lexed)
        self.assertIn("2RS1", before.expanded_tokens)
        self.ledger.publish_version(
            LexiconPublishRequest(
                family="ISO_MULTI_STD",
                version_tag="lex-2026.07",
                effective_from="2026-07-01T00:00:00Z",
                effective_to="2027-01-01T00:00:00Z",
                author="standards",
                entries=(AliasEntry("2RSR", "2RS2", "DIN", "seal"),),
                expected_lock=1,
            )
        )
        after = self.rewriter.rewrite(lexed)
        self.assertFalse(after.cache_hit)
        self.assertIn("LEXICON_HASH_CHANGED", after.invalidation_reason)
        self.assertIn("2RS2", after.expanded_tokens)
        self.assertNotIn("2RS1", after.expanded_tokens)

    def test_trap54_config_hash_change_invalidates_cache(self) -> None:
        lexed = self.lexer.lex("NU208E-TVP2-C3")
        first = self.rewriter.rewrite(lexed)
        self.assertFalse(first.cache_hit)
        changed = self.rewriter.update_config_hash("cfg-hash-v2")
        self.assertTrue(changed)
        second = self.rewriter.rewrite(lexed)
        self.assertFalse(second.cache_hit)
        self.assertEqual(second.config_hash, "cfg-hash-v2")

    def test_trap54_cyclic_alias_graph_raises_cycle_error_with_path(self) -> None:
        """TRAP-54: Cyclic rewrite rules must be detected before execution with explicit cycle path."""
        cyclic = [
            AliasEntry("2RSR", "DDU", "DIN", "seal"),
            AliasEntry("DDU", "LLU", "JIS", "seal"),
            AliasEntry("LLU", "2RSR", "JIS", "seal"),
        ]
        with self.assertRaises(RewriteCycleError) as ctx:
            self.rewriter.validate_acyclic_rules(cyclic)
        self.assertGreaterEqual(len(ctx.exception.cycle_path), 4)
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])

    def test_self_loop_rule_rejected_immediately(self) -> None:
        with self.assertRaises(RewriteCycleError):
            self.rewriter.validate_acyclic_rules([AliasEntry("C3", "C3", "ISO", "clearance")])
