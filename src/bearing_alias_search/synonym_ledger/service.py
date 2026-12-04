"""SQLite-backed versioned bearing synonym ledger with overlap detection (TRAP-25) and optimistic locking (TRAP-26)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from bearing_alias_search.catalog_db import BearingCatalogDB, stable_digest
from bearing_alias_search.synonym_ledger.contracts import (
    AliasEntry,
    LexiconPublishRequest,
    LexiconPublishResult,
    LexiconVersionRecord,
    OverlapConflictError,
    StaleRevisionError,
)


def parse_iso_utc(timestamp_text: str) -> datetime:
    normalized = timestamp_text.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def windows_overlap(start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime) -> bool:
    """Half-open interval [start, end) overlap predicate so adjacent boundaries do not collide."""
    return start_a < end_b and start_b < end_a


class SynonymLedgerService:
    """Manages versioned ISO/DIN/JIS/GB alias tables persisted in SQLite WAL."""

    def __init__(self, db: BearingCatalogDB) -> None:
        self._db = db

    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _compute_content_hash(self, family: str, entries: tuple[AliasEntry, ...]) -> str:
        canonical_rows = sorted(
            (
                item.alias_token.upper(),
                item.canonical_token.upper(),
                item.standard.upper(),
                item.category.lower(),
            )
            for item in entries
        )
        return stable_digest({"family": family, "entries": canonical_rows})

    def detect_window_overlaps(
        self,
        family: str,
        effective_from: str,
        effective_to: str,
        exclude_version: str = "",
    ) -> list[dict[str, Any]]:
        """Detect [effective_from, effective_to) overlaps against active/published versions (TRAP-25)."""
        cand_start = parse_iso_utc(effective_from)
        cand_end = parse_iso_utc(effective_to)
        if cand_end <= cand_start:
            raise ValueError(f"Invalid half-open effective window: [{effective_from}, {effective_to})")
        overlaps: list[dict[str, Any]] = []
        with self._db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT version_tag, effective_from, effective_to, status
                FROM lexicon_versions
                WHERE family = ? AND status IN ('ACTIVE', 'SCHEDULED')
                ORDER BY effective_from ASC
                """,
                (family,),
            ).fetchall()
        for row in rows:
            if exclude_version and row["version_tag"] == exclude_version:
                continue
            ex_start = parse_iso_utc(row["effective_from"])
            ex_end = parse_iso_utc(row["effective_to"])
            if windows_overlap(cand_start, cand_end, ex_start, ex_end):
                overlap_start = max(cand_start, ex_start).strftime("%Y-%m-%dT%H:%M:%SZ")
                overlap_end = min(cand_end, ex_end).strftime("%Y-%m-%dT%H:%M:%SZ")
                overlaps.append(
                    {
                        "existing_version": row["version_tag"],
                        "existing_window": [row["effective_from"], row["effective_to"]],
                        "overlap_window": [overlap_start, overlap_end],
                        "interval_rule": "half_open_[start,end)",
                    }
                )
        return overlaps

    def publish_version(
        self,
        request: LexiconPublishRequest,
        allow_record_conflict: bool = True,
    ) -> LexiconPublishResult:
        """Publish a new alias lexicon version enforcing overlap checks (TRAP-25) and optimistic locking (TRAP-26)."""
        cand_start = parse_iso_utc(request.effective_from)
        cand_end = parse_iso_utc(request.effective_to)
        if cand_end <= cand_start:
            raise ValueError("effective_to must be strictly greater than effective_from")
        overlaps = self.detect_window_overlaps(
            request.family,
            request.effective_from,
            request.effective_to,
            exclude_version=request.version_tag,
        )
        content_hash = self._compute_content_hash(request.family, request.entries)
        now_iso = self._now_iso()
        if overlaps:
            if allow_record_conflict:
                with self._db.transaction() as conn:
                    fam_row = conn.execute(
                        "SELECT revision_lock FROM lexicon_families WHERE family = ?",
                        (request.family,),
                    ).fetchone()
                    current_lock = int(fam_row["revision_lock"]) if fam_row else 0
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO lexicon_versions
                        (family, version_tag, effective_from, effective_to, author, status, conflict_flag, content_hash, revision_lock, created_at)
                        VALUES (?, ?, ?, ?, ?, 'CONFLICT_REJECTED', 'OVERLAP_CONFLICT', ?, ?, ?)
                        """,
                        (
                            request.family,
                            request.version_tag,
                            request.effective_from,
                            request.effective_to,
                            request.author,
                            content_hash,
                            current_lock,
                            now_iso,
                        ),
                    )
                return LexiconPublishResult(
                    accepted=False,
                    version_tag=request.version_tag,
                    status="CONFLICT_REJECTED",
                    conflict_flag="OVERLAP_CONFLICT",
                    revision_lock=current_lock,
                    content_hash=content_hash,
                    overlaps=tuple(overlaps),
                )
            raise OverlapConflictError(request.version_tag, overlaps)

        with self._db.transaction() as conn:
            fam_row = conn.execute(
                "SELECT active_version_tag, revision_lock FROM lexicon_families WHERE family = ?",
                (request.family,),
            ).fetchone()
            if fam_row is None:
                if request.expected_lock is not None and request.expected_lock != 0:
                    raise StaleRevisionError(request.family, request.expected_lock, 0)
                next_lock = 1
                conn.execute(
                    """
                    INSERT INTO lexicon_families (family, active_version_tag, revision_lock, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (request.family, request.version_tag, next_lock, now_iso),
                )
            else:
                current_lock = int(fam_row["revision_lock"])
                if request.expected_lock is not None and request.expected_lock != current_lock:
                    raise StaleRevisionError(request.family, request.expected_lock, current_lock)
                next_lock = current_lock + 1
                cursor = conn.execute(
                    """
                    UPDATE lexicon_families
                    SET active_version_tag = ?, revision_lock = ?, updated_at = ?
                    WHERE family = ? AND revision_lock = ?
                    """,
                    (request.version_tag, next_lock, now_iso, request.family, current_lock),
                )
                if cursor.rowcount != 1:
                    raise StaleRevisionError(request.family, current_lock, current_lock + 1)
                conn.execute(
                    """
                    UPDATE lexicon_versions
                    SET status = 'SCHEDULED'
                    WHERE family = ? AND status = 'ACTIVE'
                    """,
                    (request.family,),
                )
            conn.execute(
                """
                INSERT INTO lexicon_versions
                (family, version_tag, effective_from, effective_to, author, status, conflict_flag, content_hash, revision_lock, created_at)
                VALUES (?, ?, ?, ?, ?, 'ACTIVE', '', ?, ?, ?)
                """,
                (
                    request.family,
                    request.version_tag,
                    request.effective_from,
                    request.effective_to,
                    request.author,
                    content_hash,
                    next_lock,
                    now_iso,
                ),
            )
            for entry in request.entries:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO lexicon_entries
                    (version_tag, alias_token, canonical_token, standard, category)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        request.version_tag,
                        entry.alias_token.upper(),
                        entry.canonical_token.upper(),
                        entry.standard.upper(),
                        entry.category.lower(),
                    ),
                )
        return LexiconPublishResult(
            accepted=True,
            version_tag=request.version_tag,
            status="ACTIVE",
            conflict_flag="",
            revision_lock=next_lock,
            content_hash=content_hash,
            overlaps=(),
        )

    def update_entry_optimistic(
        self,
        family: str,
        expected_lock: int,
        entry: AliasEntry,
    ) -> LexiconVersionRecord:
        """Mutate active version alias entry only if expected_lock matches persisted revision_lock (TRAP-26)."""
        now_iso = self._now_iso()
        with self._db.transaction() as conn:
            fam_row = conn.execute(
                "SELECT active_version_tag, revision_lock FROM lexicon_families WHERE family = ?",
                (family,),
            ).fetchone()
            if fam_row is None:
                raise KeyError(f"Unknown lexicon family: {family}")
            current_lock = int(fam_row["revision_lock"])
            active_tag = str(fam_row["active_version_tag"])
            if expected_lock != current_lock:
                raise StaleRevisionError(family, expected_lock, current_lock)
            next_lock = current_lock + 1
            cursor = conn.execute(
                """
                UPDATE lexicon_families
                SET revision_lock = ?, updated_at = ?
                WHERE family = ? AND revision_lock = ?
                """,
                (next_lock, now_iso, family, current_lock),
            )
            if cursor.rowcount != 1:
                raise StaleRevisionError(family, expected_lock, current_lock + 1)
            conn.execute(
                """
                INSERT OR REPLACE INTO lexicon_entries
                (version_tag, alias_token, canonical_token, standard, category)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    active_tag,
                    entry.alias_token.upper(),
                    entry.canonical_token.upper(),
                    entry.standard.upper(),
                    entry.category.lower(),
                ),
            )
            entry_rows = conn.execute(
                """
                SELECT alias_token, canonical_token, standard, category
                FROM lexicon_entries
                WHERE version_tag = ?
                ORDER BY alias_token ASC, standard ASC
                """,
                (active_tag,),
            ).fetchall()
            entries = tuple(
                AliasEntry(
                    alias_token=r["alias_token"],
                    canonical_token=r["canonical_token"],
                    standard=r["standard"],
                    category=r["category"],
                )
                for r in entry_rows
            )
            new_hash = self._compute_content_hash(family, entries)
            conn.execute(
                """
                UPDATE lexicon_versions
                SET content_hash = ?, revision_lock = ?
                WHERE version_tag = ?
                """,
                (new_hash, next_lock, active_tag),
            )
        return self.get_active_version(family)

    def get_active_version(self, family: str = "ISO_MULTI_STD") -> LexiconVersionRecord:
        with self._db.transaction() as conn:
            fam_row = conn.execute(
                "SELECT active_version_tag, revision_lock FROM lexicon_families WHERE family = ?",
                (family,),
            ).fetchone()
            if fam_row is None:
                raise KeyError(f"No active lexicon found for family: {family}")
            active_tag = str(fam_row["active_version_tag"])
            ver_row = conn.execute(
                """
                SELECT family, version_tag, effective_from, effective_to, author, status, conflict_flag, content_hash, revision_lock
                FROM lexicon_versions
                WHERE version_tag = ?
                """,
                (active_tag,),
            ).fetchone()
            entry_rows = conn.execute(
                """
                SELECT alias_token, canonical_token, standard, category
                FROM lexicon_entries
                WHERE version_tag = ?
                ORDER BY alias_token ASC, standard ASC
                """,
                (active_tag,),
            ).fetchall()
        entries = tuple(
            AliasEntry(
                alias_token=r["alias_token"],
                canonical_token=r["canonical_token"],
                standard=r["standard"],
                category=r["category"],
            )
            for r in entry_rows
        )
        return LexiconVersionRecord(
            family=ver_row["family"],
            version_tag=ver_row["version_tag"],
            effective_from=ver_row["effective_from"],
            effective_to=ver_row["effective_to"],
            author=ver_row["author"],
            status=ver_row["status"],
            conflict_flag=ver_row["conflict_flag"],
            content_hash=ver_row["content_hash"],
            revision_lock=int(fam_row["revision_lock"]),
            entries=entries,
        )

    def list_versions(self, family: str = "ISO_MULTI_STD") -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT family, version_tag, effective_from, effective_to, author, status, conflict_flag, content_hash, revision_lock, created_at
                FROM lexicon_versions
                WHERE family = ?
                ORDER BY version_id ASC
                """,
                (family,),
            ).fetchall()
        return [dict(row) for row in rows]
