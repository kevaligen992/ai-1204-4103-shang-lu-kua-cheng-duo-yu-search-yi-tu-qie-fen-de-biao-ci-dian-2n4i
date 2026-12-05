"""Service facade for SQLite WAL parse traces, batch lineage, and rollback audits."""

from __future__ import annotations

from typing import Any

from travel_intent_parser.core.geo_vault import GeoVault
from travel_intent_parser.geo_lexicon_hotload.contracts import LexiconSnapshot
from travel_intent_parser.intent_trace_store.contracts import (
    BatchImpactSummary,
    ParseTraceRecord,
    RollbackAuditEntry,
)
from travel_intent_parser.intent_trace_store.lineage_ledger import (
    compute_batch_impact_summaries,
    insert_audit_event,
    insert_parse_trace,
    query_audit_events,
    query_trace_records,
)
from travel_intent_parser.itinerary_slots.contracts import StructuredItinerary
from travel_intent_parser.landmark_disambiguator.contracts import DisambiguationDecision
from travel_intent_parser.route_rewrite_pack.contracts import RouteRewritePack


class IntentTraceStoreService:
    """Persists parse traces and lexicon lifecycle audits across gateway runs."""

    def __init__(self, vault: GeoVault) -> None:
        self._vault = vault

    def record_parse_trace(
        self,
        snapshot: LexiconSnapshot,
        decision: DisambiguationDecision,
        itinerary: StructuredItinerary,
        pack: RouteRewritePack,
        trace_id: str | None = None,
    ) -> ParseTraceRecord:
        """Persist a verified cross-module parse trace record."""
        return insert_parse_trace(
            vault=self._vault,
            snapshot=snapshot,
            decision=decision,
            itinerary=itinerary,
            pack=pack,
            trace_id=trace_id,
        )

    def record_lexicon_audit(
        self,
        event_type: str,
        previous_batch_id: str | None,
        active_batch_id: str,
        active_checksum: str,
        invalidated_cache_entries: int,
        operator_note: str,
    ) -> RollbackAuditEntry:
        """Persist a hotload or rollback transition with cache invalidation count."""
        return insert_audit_event(
            vault=self._vault,
            event_type=event_type,
            previous_batch_id=previous_batch_id,
            active_batch_id=active_batch_id,
            active_checksum=active_checksum,
            invalidated_cache_entries=invalidated_cache_entries,
            operator_note=operator_note,
        )

    def list_traces(
        self,
        batch_id: str | None = None,
        ood_only: bool = False,
        limit: int = 50,
    ) -> list[ParseTraceRecord]:
        """Fetch recent parse traces filtered by batch_id or OOD status."""
        return query_trace_records(
            vault=self._vault,
            batch_id=batch_id,
            ood_only=ood_only,
            limit=limit,
        )

    def list_audits(self, limit: int = 50) -> list[RollbackAuditEntry]:
        """Fetch recent hotload and rollback audit records."""
        return query_audit_events(vault=self._vault, limit=limit)

    def batch_impacts(self) -> list[BatchImpactSummary]:
        """Summarize trace throughput, cache hits, and lineage consistency per batch."""
        return compute_batch_impact_summaries(self._vault)

    def build_diagnostics_snapshot(self, limit: int = 20) -> dict[str, Any]:
        """Return combined traces, audit history, and per-batch impact report."""
        traces = self.list_traces(limit=limit)
        audits = self.list_audits(limit=limit)
        impacts = self.batch_impacts()
        return {
            "journal_mode": self._vault.journal_mode(),
            "trace_count": len(traces),
            "audit_count": len(audits),
            "batch_impacts": [item.to_dict() for item in impacts],
            "audits": [entry.to_dict() for entry in audits],
            "traces": [record.to_dict() for record in traces],
        }
