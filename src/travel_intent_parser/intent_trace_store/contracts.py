"""Public data contracts for persisted parse traces and cross-module batch lineage."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LineageSummary:
    """Cross-module dictionary batch lineage verified across four downstream modules."""

    lexicon_batch_id: str
    lexicon_checksum: str
    disambiguator_batch_id: str
    disambiguator_checksum: str
    rewrite_pack_batch_id: str
    rewrite_pack_checksum: str
    itinerary_valid: bool
    lineage_consistent: bool
    modules_participating: tuple[str, ...] = (
        "geo_lexicon_hotload",
        "landmark_disambiguator",
        "itinerary_slots",
        "route_rewrite_pack",
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lexicon_batch_id": self.lexicon_batch_id,
            "lexicon_checksum": self.lexicon_checksum,
            "disambiguator_batch_id": self.disambiguator_batch_id,
            "disambiguator_checksum": self.disambiguator_checksum,
            "rewrite_pack_batch_id": self.rewrite_pack_batch_id,
            "rewrite_pack_checksum": self.rewrite_pack_checksum,
            "itinerary_valid": self.itinerary_valid,
            "lineage_consistent": self.lineage_consistent,
            "modules_participating": list(self.modules_participating),
        }


@dataclass(frozen=True)
class ParseTraceRecord:
    """Persisted parse trace linking raw query, rewrite pack, OOD ruling, and batch lineage."""

    trace_id: str
    raw_query: str
    locale: str
    policy_profile: str
    batch_id: str
    lexicon_checksum: str
    cache_status: str
    ood_rejected: bool
    top_confidence: float
    lineage: LineageSummary
    pack_snapshot: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "raw_query": self.raw_query,
            "locale": self.locale,
            "policy_profile": self.policy_profile,
            "batch_id": self.batch_id,
            "lexicon_checksum": self.lexicon_checksum,
            "cache_status": self.cache_status,
            "ood_rejected": self.ood_rejected,
            "top_confidence": round(self.top_confidence, 6),
            "lineage": self.lineage.to_dict(),
            "pack_snapshot": dict(self.pack_snapshot),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class RollbackAuditEntry:
    """Persisted audit record for every geo-lexicon hotload or rollback transition."""

    audit_id: int
    event_type: str
    previous_batch_id: str | None
    active_batch_id: str
    active_checksum: str
    invalidated_cache_entries: int
    operator_note: str
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "event_type": self.event_type,
            "previous_batch_id": self.previous_batch_id,
            "active_batch_id": self.active_batch_id,
            "active_checksum": self.active_checksum,
            "invalidated_cache_entries": self.invalidated_cache_entries,
            "operator_note": self.operator_note,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class BatchImpactSummary:
    """Aggregated trace statistics per dictionary batch stored in SQLite WAL."""

    batch_id: str
    total_traces: int
    ood_rejected_count: int
    cache_hit_count: int
    mean_top_confidence: float
    consistent_lineage_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "total_traces": self.total_traces,
            "ood_rejected_count": self.ood_rejected_count,
            "cache_hit_count": self.cache_hit_count,
            "mean_top_confidence": round(self.mean_top_confidence, 6),
            "consistent_lineage_count": self.consistent_lineage_count,
        }
