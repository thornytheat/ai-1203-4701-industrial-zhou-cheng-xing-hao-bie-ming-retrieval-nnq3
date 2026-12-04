"""Contracts and domain exceptions for multi-standard bearing synonym ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class OverlapConflictError(ValueError):
    """Raised when a candidate lexicon effective window overlaps an existing version."""

    def __init__(self, version_tag: str, conflicts: list[dict[str, Any]]) -> None:
        self.version_tag = version_tag
        self.conflicts = conflicts
        super().__init__(f"OVERLAP_CONFLICT for {version_tag}: {len(conflicts)} overlapping window(s)")


class StaleRevisionError(RuntimeError):
    """Raised when optimistic-lock expected revision lags behind persisted revision_lock."""

    def __init__(self, family: str, expected_lock: int, actual_lock: int) -> None:
        self.family = family
        self.expected_lock = expected_lock
        self.actual_lock = actual_lock
        super().__init__(
            f"STALE_REVISION_REJECTED for {family}: expected_lock={expected_lock}, actual_lock={actual_lock}"
        )


@dataclass(frozen=True)
class AliasEntry:
    alias_token: str
    canonical_token: str
    standard: str
    category: str

    def to_dict(self) -> dict[str, str]:
        return {
            "alias_token": self.alias_token.upper(),
            "canonical_token": self.canonical_token.upper(),
            "standard": self.standard.upper(),
            "category": self.category.lower(),
        }


@dataclass(frozen=True)
class LexiconPublishRequest:
    family: str
    version_tag: str
    effective_from: str
    effective_to: str
    author: str
    entries: tuple[AliasEntry, ...]
    expected_lock: int | None = None


@dataclass(frozen=True)
class LexiconVersionRecord:
    family: str
    version_tag: str
    effective_from: str
    effective_to: str
    author: str
    status: str
    conflict_flag: str
    content_hash: str
    revision_lock: int
    entries: tuple[AliasEntry, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "version_tag": self.version_tag,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "author": self.author,
            "status": self.status,
            "conflict_flag": self.conflict_flag,
            "content_hash": self.content_hash,
            "revision_lock": self.revision_lock,
            "entry_count": len(self.entries),
            "entries": [entry.to_dict() for entry in self.entries],
        }


@dataclass(frozen=True)
class LexiconPublishResult:
    accepted: bool
    version_tag: str
    status: str
    conflict_flag: str
    revision_lock: int
    content_hash: str
    overlaps: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "version_tag": self.version_tag,
            "status": self.status,
            "conflict_flag": self.conflict_flag,
            "revision_lock": self.revision_lock,
            "content_hash": self.content_hash,
            "overlaps": list(self.overlaps),
        }
