"""Bearing suffix rewrite service with DAG cycle guard and upstream-hash cache invalidation (TRAP-54)."""

from __future__ import annotations

from typing import Any

from bearing_alias_search.iso_code_lexer.contracts import LexedQuery
from bearing_alias_search.suffix_rewriter.contracts import (
    RewriteCacheKey,
    RewriteCycleError,
    RewriteExpansion,
    RewriteStep,
)
from bearing_alias_search.synonym_ledger.contracts import AliasEntry, LexiconVersionRecord
from bearing_alias_search.synonym_ledger.service import SynonymLedgerService


class SuffixRewriterService:
    """Rewrites multi-standard bearing suffixes and invalidates cached plans on lexicon/config change."""

    def __init__(
        self,
        ledger: SynonymLedgerService,
        code_version: str = "bas-2026.12.1",
        config_hash: str = "default-cfg",
        max_hops: int = 6,
    ) -> None:
        self._ledger = ledger
        self._code_version = code_version
        self._config_hash = config_hash
        self._max_hops = max_hops
        self._cache: dict[str, RewriteExpansion] = {}
        self._last_upstream_signature: tuple[str, str, str] = ("", "", "")
        self._invalidation_events: list[dict[str, str]] = []

    @property
    def config_hash(self) -> str:
        return self._config_hash

    def update_config_hash(self, new_config_hash: str) -> bool:
        """Update active config digest and trigger cache invalidation if changed (TRAP-54)."""
        if new_config_hash != self._config_hash:
            previous = self._config_hash
            self._config_hash = new_config_hash
            self._cache.clear()
            self._invalidation_events.append(
                {"reason": "CONFIG_HASH_CHANGED", "previous": previous, "current": new_config_hash}
            )
            return True
        return False

    def validate_acyclic_rules(self, entries: tuple[AliasEntry, ...] | list[AliasEntry]) -> list[str]:
        """Run DFS cycle detection across alias->canonical rewrite edges (TRAP-54)."""
        adjacency: dict[str, list[str]] = {}
        nodes: set[str] = set()
        for item in entries:
            src = item.alias_token.upper()
            dst = item.canonical_token.upper()
            nodes.add(src)
            nodes.add(dst)
            if src == dst:
                raise RewriteCycleError([src, dst])
            adjacency.setdefault(src, []).append(dst)
        state: dict[str, int] = {}
        stack: list[str] = []
        topo_order: list[str] = []

        def visit(node: str) -> None:
            state[node] = 1
            stack.append(node)
            for nxt in sorted(adjacency.get(node, [])):
                nxt_state = state.get(nxt, 0)
                if nxt_state == 1:
                    cycle_start = stack.index(nxt)
                    raise RewriteCycleError(stack[cycle_start:] + [nxt])
                if nxt_state == 0:
                    visit(nxt)
            stack.pop()
            state[node] = 2
            topo_order.append(node)

        for node in sorted(nodes):
            if state.get(node, 0) == 0:
                visit(node)
        topo_order.reverse()
        return topo_order

    def _build_lookup_map(self, entries: tuple[AliasEntry, ...]) -> dict[str, AliasEntry]:
        self.validate_acyclic_rules(entries)
        lookup: dict[str, AliasEntry] = {}
        for item in sorted(entries, key=lambda x: (x.alias_token.upper(), x.standard.upper())):
            key = item.alias_token.upper()
            if key not in lookup:
                lookup[key] = item
        return lookup

    def _check_upstream_invalidation(self, active_version: LexiconVersionRecord) -> str:
        current_sig = (self._code_version, self._config_hash, active_version.content_hash)
        if self._last_upstream_signature == ("", "", ""):
            self._last_upstream_signature = current_sig
            return ""
        if current_sig != self._last_upstream_signature:
            reasons: list[str] = []
            if current_sig[0] != self._last_upstream_signature[0]:
                reasons.append("CODE_VERSION_CHANGED")
            if current_sig[1] != self._last_upstream_signature[1]:
                reasons.append("CONFIG_HASH_CHANGED")
            if current_sig[2] != self._last_upstream_signature[2]:
                reasons.append("LEXICON_HASH_CHANGED")
            reason_text = "+".join(reasons)
            self._cache.clear()
            self._last_upstream_signature = current_sig
            self._invalidation_events.append(
                {
                    "reason": reason_text,
                    "version_tag": active_version.version_tag,
                    "lexicon_hash": active_version.content_hash[:12],
                }
            )
            return reason_text
        return ""

    def _collect_source_tokens(self, lexed: LexedQuery) -> list[str]:
        tokens: list[str] = []
        for tok in lexed.tokens:
            if tok.subtokens:
                for sub in tok.subtokens:
                    if sub not in tokens:
                        tokens.append(sub)
            elif tok.normalized.isascii() and tok.normalized not in tokens:
                tokens.append(tok.normalized)
        return tokens

    def rewrite(
        self,
        lexed: LexedQuery,
        family: str = "ISO_MULTI_STD",
        active_version: LexiconVersionRecord | None = None,
    ) -> RewriteExpansion:
        """Rewrite bearing series & suffixes using active lexicon version with strict cache key validation."""
        version_rec = active_version if active_version is not None else self._ledger.get_active_version(family)
        invalidation_reason = self._check_upstream_invalidation(version_rec)
        cache_key = RewriteCacheKey(
            code_version=self._code_version,
            config_hash=self._config_hash,
            lexicon_version_tag=version_rec.version_tag,
            lexicon_content_hash=version_rec.content_hash,
            normalized_query=lexed.normalized_query,
        )
        fingerprint = cache_key.as_fingerprint()
        cached = self._cache.get(fingerprint)
        if cached is not None:
            return RewriteExpansion(
                raw_query=lexed.raw_query,
                normalized_query=cached.normalized_query,
                canonical_series=cached.canonical_series,
                expanded_tokens=cached.expanded_tokens,
                steps=cached.steps,
                lexicon_version_tag=cached.lexicon_version_tag,
                lexicon_content_hash=cached.lexicon_content_hash,
                config_hash=cached.config_hash,
                cache_fingerprint=fingerprint,
                cache_hit=True,
                invalidation_reason="",
                extra_flags=cached.extra_flags,
            )

        lookup = self._build_lookup_map(version_rec.entries)
        source_tokens = self._collect_source_tokens(lexed)
        expanded: list[str] = []
        steps: list[RewriteStep] = []
        canonical_series = lexed.base_series

        for token in source_tokens:
            current = token.upper()
            if current not in expanded:
                expanded.append(current)
            hop = 0
            visited = {current}
            while current in lookup and hop < self._max_hops:
                rule = lookup[current]
                target = rule.canonical_token.upper()
                if target in visited:
                    raise RewriteCycleError(list(visited) + [target])
                visited.add(target)
                hop += 1
                steps.append(
                    RewriteStep(
                        source_token=current,
                        target_token=target,
                        standard=rule.standard,
                        category=rule.category,
                        hop_index=hop,
                    )
                )
                if "-" in target:
                    parts = [p for p in target.split("-") if p]
                    for idx, part in enumerate(parts):
                        if part not in expanded:
                            expanded.append(part)
                        if idx == 0 and rule.category == "series":
                            canonical_series = part
                    current = parts[0]
                else:
                    if target not in expanded:
                        expanded.append(target)
                    if rule.category == "series":
                        canonical_series = target
                    current = target

        expansion = RewriteExpansion(
            raw_query=lexed.raw_query,
            normalized_query=lexed.normalized_query,
            canonical_series=canonical_series,
            expanded_tokens=tuple(expanded),
            steps=tuple(steps),
            lexicon_version_tag=version_rec.version_tag,
            lexicon_content_hash=version_rec.content_hash,
            config_hash=self._config_hash,
            cache_fingerprint=fingerprint,
            cache_hit=False,
            invalidation_reason=invalidation_reason,
            extra_flags=("REWRITTEN",) if steps else ("PASS_THROUGH",),
        )
        self._cache[fingerprint] = expansion
        return expansion

    def cache_diagnostics(self) -> dict[str, Any]:
        return {
            "cached_entries": len(self._cache),
            "code_version": self._code_version,
            "config_hash": self._config_hash,
            "invalidation_events": list(self._invalidation_events),
        }
