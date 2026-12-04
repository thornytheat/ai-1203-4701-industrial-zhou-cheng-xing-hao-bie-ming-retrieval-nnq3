"""Unit tests for synonym_ledger covering TRAP-25 window overlap and TRAP-26 optimistic locking."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bearing_alias_search.catalog_db import BearingCatalogDB
from bearing_alias_search.synonym_ledger.contracts import (
    AliasEntry,
    LexiconPublishRequest,
    OverlapConflictError,
    StaleRevisionError,
)
from bearing_alias_search.synonym_ledger.service import SynonymLedgerService


class TestSynonymLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ledger.sqlite3"
        self.db = BearingCatalogDB(self.db_path)
        self.ledger = SynonymLedgerService(self.db)
        self.v1_entries = (
            AliasEntry("2RSR", "2RS1", "DIN", "seal"),
            AliasEntry("DDU", "2RS1", "JIS", "seal"),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish_v1(self) -> None:
        res = self.ledger.publish_version(
            LexiconPublishRequest(
                family="ISO_MULTI_STD",
                version_tag="lex-2026.01",
                effective_from="2026-01-01T00:00:00Z",
                effective_to="2026-07-01T00:00:00Z",
                author="standards",
                entries=self.v1_entries,
                expected_lock=0,
            )
        )
        self.assertTrue(res.accepted)

    def test_publish_initial_version_and_reload_from_new_connection(self) -> None:
        self._publish_v1()
        reopened = SynonymLedgerService(BearingCatalogDB(self.db_path))
        active = reopened.get_active_version("ISO_MULTI_STD")
        self.assertEqual(active.version_tag, "lex-2026.01")
        self.assertEqual(active.revision_lock, 1)
        self.assertEqual(len(active.entries), 2)

    def test_adjacent_half_open_window_succeeds_without_conflict(self) -> None:
        self._publish_v1()
        res = self.ledger.publish_version(
            LexiconPublishRequest(
                family="ISO_MULTI_STD",
                version_tag="lex-2026.07",
                effective_from="2026-07-01T00:00:00Z",
                effective_to="2027-01-01T00:00:00Z",
                author="standards",
                entries=(AliasEntry("ZZ", "2Z", "JIS", "seal"),),
                expected_lock=1,
            )
        )
        self.assertTrue(res.accepted)
        self.assertEqual(res.revision_lock, 2)
        self.assertEqual(self.ledger.get_active_version().version_tag, "lex-2026.07")

    def test_trap25_overlapping_effective_window_flagged_and_rejected(self) -> None:
        """TRAP-25: Overlapping effective window must be marked OVERLAP_CONFLICT and not activated."""
        self._publish_v1()
        req = LexiconPublishRequest(
            family="ISO_MULTI_STD",
            version_tag="lex-2026.05-bad",
            effective_from="2026-05-01T00:00:00Z",
            effective_to="2026-09-01T00:00:00Z",
            author="buyer",
            entries=(AliasEntry("2RSR", "2Z", "DIN", "seal"),),
        )
        res = self.ledger.publish_version(req, allow_record_conflict=True)
        self.assertFalse(res.accepted)
        self.assertEqual(res.conflict_flag, "OVERLAP_CONFLICT")
        self.assertEqual(len(res.overlaps), 1)
        self.assertEqual(res.overlaps[0]["overlap_window"], ["2026-05-01T00:00:00Z", "2026-07-01T00:00:00Z"])
        self.assertEqual(self.ledger.get_active_version().version_tag, "lex-2026.01")

    def test_trap25_strict_overlap_raises_exception(self) -> None:
        self._publish_v1()
        with self.assertRaises(OverlapConflictError):
            self.ledger.publish_version(
                LexiconPublishRequest(
                    family="ISO_MULTI_STD",
                    version_tag="lex-2026.03-bad",
                    effective_from="2026-03-01T00:00:00Z",
                    effective_to="2026-04-01T00:00:00Z",
                    author="buyer",
                    entries=(AliasEntry("ZZ", "2Z", "JIS", "seal"),),
                ),
                allow_record_conflict=False,
            )

    def test_trap26_stale_optimistic_lock_rejected_on_update_and_publish(self) -> None:
        """TRAP-26: Stale revision_lock write must be rejected without overwriting newer revision."""
        self._publish_v1()
        updated = self.ledger.update_entry_optimistic(
            family="ISO_MULTI_STD",
            expected_lock=1,
            entry=AliasEntry("LLU", "2RS1", "JIS", "seal"),
        )
        self.assertEqual(updated.revision_lock, 2)
        with self.assertRaises(StaleRevisionError) as ctx:
            self.ledger.update_entry_optimistic(
                family="ISO_MULTI_STD",
                expected_lock=1,
                entry=AliasEntry("LLU", "2Z", "JIS", "seal"),
            )
        self.assertEqual(ctx.exception.expected_lock, 1)
        self.assertEqual(ctx.exception.actual_lock, 2)
        active = self.ledger.get_active_version()
        llu = [e for e in active.entries if e.alias_token == "LLU"][0]
        self.assertEqual(llu.canonical_token, "2RS1")

    def test_invalid_reversed_window_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.ledger.publish_version(
                LexiconPublishRequest(
                    family="ISO_MULTI_STD",
                    version_tag="lex-invalid",
                    effective_from="2026-08-01T00:00:00Z",
                    effective_to="2026-07-01T00:00:00Z",
                    author="standards",
                    entries=self.v1_entries,
                )
            )
