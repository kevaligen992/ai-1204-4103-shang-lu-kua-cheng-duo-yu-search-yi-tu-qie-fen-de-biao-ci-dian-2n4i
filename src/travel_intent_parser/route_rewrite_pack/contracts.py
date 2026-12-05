"""Public data contracts for multi-intent rewrite packs and versioned cache stamps."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RewriteClause:
    """Single downstream search-vertical rewrite clause (flight, rail, hotel, or policy)."""

    vertical: str
    clause_id: str
    priority: int
    query_terms: tuple[str, ...]
    filters: dict[str, Any] = field(default_factory=dict)
    boost_weight: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "vertical": self.vertical,
            "clause_id": self.clause_id,
            "priority": self.priority,
            "query_terms": list(self.query_terms),
            "filters": dict(self.filters),
            "boost_weight": round(self.boost_weight, 4),
        }


@dataclass(frozen=True)
class CacheStamp:
    """Lexicon-version binding attached to every cached rewrite pack."""

    cache_key: str
    batch_id: str
    lexicon_checksum: str
    cache_status: str
    generation: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "batch_id": self.batch_id,
            "lexicon_checksum": self.lexicon_checksum,
            "cache_status": self.cache_status,
            "generation": self.generation,
        }


@dataclass(frozen=True)
class RouteRewritePack:
    """Structured multi-intent travel rewrite pack emitted to search/ranking engines."""

    pack_id: str
    raw_query: str
    canonical_query: str
    locale: str
    policy_profile: str
    ood_rejected: bool
    ood_reason: str
    clauses: tuple[RewriteClause, ...]
    disambiguated_ids: tuple[str, ...]
    warnings: tuple[str, ...]
    cache_stamp: CacheStamp

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "raw_query": self.raw_query,
            "canonical_query": self.canonical_query,
            "locale": self.locale,
            "policy_profile": self.policy_profile,
            "ood_rejected": self.ood_rejected,
            "ood_reason": self.ood_reason,
            "disambiguated_ids": list(self.disambiguated_ids),
            "warnings": list(self.warnings),
            "cache_stamp": self.cache_stamp.to_dict(),
            "clauses": [clause.to_dict() for clause in self.clauses],
        }


@dataclass(frozen=True)
class CacheDiagnostics:
    """Observable counters for lexicon-versioned rewrite pack cache behavior."""

    active_batch_id: str
    active_checksum: str
    generation: int
    current_size: int
    max_entries: int
    hits: int
    misses: int
    invalidations: int
    evictions: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_batch_id": self.active_batch_id,
            "active_checksum": self.active_checksum,
            "generation": self.generation,
            "current_size": self.current_size,
            "max_entries": self.max_entries,
            "hits": self.hits,
            "misses": self.misses,
            "invalidations": self.invalidations,
            "evictions": self.evictions,
        }
