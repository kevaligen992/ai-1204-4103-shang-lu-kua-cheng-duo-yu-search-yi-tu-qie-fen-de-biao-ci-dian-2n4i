"""SQLite WAL ledger for parse trace lineage verification and rollback auditing."""

from __future__ import annotations

import json
import uuid
from typing import Any

from travel_intent_parser.core.geo_vault import GeoVault, utc_now_iso
from travel_intent_parser.geo_lexicon_hotload.contracts import LexiconSnapshot
from travel_intent_parser.intent_trace_store.contracts import (
    BatchImpactSummary,
    LineageSummary,
    ParseTraceRecord,
    RollbackAuditEntry,
)
from travel_intent_parser.itinerary_slots.contracts import StructuredItinerary
from travel_intent_parser.landmark_disambiguator.contracts import DisambiguationDecision
from travel_intent_parser.route_rewrite_pack.contracts import RouteRewritePack


def build_verified_lineage(
    snapshot: LexiconSnapshot,
    decision: DisambiguationDecision,
    itinerary: StructuredItinerary,
    pack: RouteRewritePack,
) -> LineageSummary:
    """Verify dictionary batch_id and checksum alignment across four participating modules."""
    consistent = (
        snapshot.batch_id == decision.batch_id == pack.cache_stamp.batch_id
        and snapshot.checksum == decision.lexicon_checksum == pack.cache_stamp.lexicon_checksum
    )
    return LineageSummary(
        lexicon_batch_id=snapshot.batch_id,
        lexicon_checksum=snapshot.checksum,
        disambiguator_batch_id=decision.batch_id,
        disambiguator_checksum=decision.lexicon_checksum,
        rewrite_pack_batch_id=pack.cache_stamp.batch_id,
        rewrite_pack_checksum=pack.cache_stamp.lexicon_checksum,
        itinerary_valid=itinerary.valid,
        lineage_consistent=consistent,
    )


def insert_parse_trace(
    vault: GeoVault,
    snapshot: LexiconSnapshot,
    decision: DisambiguationDecision,
    itinerary: StructuredItinerary,
    pack: RouteRewritePack,
    trace_id: str | None = None,
) -> ParseTraceRecord:
    """Persist an end-to-end parse trace record and verified lineage into SQLite WAL."""
    tid = trace_id or f"tr_{uuid.uuid4().hex[:16]}"
    now = utc_now_iso()
    lineage = build_verified_lineage(snapshot, decision, itinerary, pack)
    pack_dict = pack.to_dict()

    with vault.transaction() as conn:
        conn.execute(
            """
            INSERT INTO intent_parse_traces (
                trace_id, raw_query, locale, policy_profile, batch_id, lexicon_checksum,
                cache_status, ood_rejected, top_confidence, lineage_json, pack_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid,
                pack.raw_query,
                pack.locale,
                pack.policy_profile,
                snapshot.batch_id,
                snapshot.checksum,
                pack.cache_stamp.cache_status,
                1 if decision.ood_rejected else 0,
                float(decision.top_confidence),
                json.dumps(lineage.to_dict(), ensure_ascii=False),
                json.dumps(pack_dict, ensure_ascii=False),
                now,
            ),
        )

    return ParseTraceRecord(
        trace_id=tid,
        raw_query=pack.raw_query,
        locale=pack.locale,
        policy_profile=pack.policy_profile,
        batch_id=snapshot.batch_id,
        lexicon_checksum=snapshot.checksum,
        cache_status=pack.cache_stamp.cache_status,
        ood_rejected=decision.ood_rejected,
        top_confidence=decision.top_confidence,
        lineage=lineage,
        pack_snapshot=pack_dict,
        created_at=now,
    )


def insert_audit_event(
    vault: GeoVault,
    event_type: str,
    previous_batch_id: str | None,
    active_batch_id: str,
    active_checksum: str,
    invalidated_cache_entries: int,
    operator_note: str,
) -> RollbackAuditEntry:
    """Persist a hotload or rollback audit event into SQLite WAL."""
    now = utc_now_iso()
    with vault.transaction() as conn:
        cursor = conn.execute(
            """
            INSERT INTO lexicon_audit_events (
                event_type, previous_batch_id, active_batch_id, active_checksum,
                invalidated_cache_entries, operator_note, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                previous_batch_id,
                active_batch_id,
                active_checksum,
                int(invalidated_cache_entries),
                operator_note,
                now,
            ),
        )
        audit_id = int(cursor.lastrowid or 0)
    return RollbackAuditEntry(
        audit_id=audit_id,
        event_type=event_type,
        previous_batch_id=previous_batch_id,
        active_batch_id=active_batch_id,
        active_checksum=active_checksum,
        invalidated_cache_entries=int(invalidated_cache_entries),
        operator_note=operator_note,
        recorded_at=now,
    )


def _row_to_trace(row: Any) -> ParseTraceRecord:
    lin_raw = json.loads(str(row["lineage_json"]))
    lineage = LineageSummary(
        lexicon_batch_id=str(lin_raw["lexicon_batch_id"]),
        lexicon_checksum=str(lin_raw["lexicon_checksum"]),
        disambiguator_batch_id=str(lin_raw["disambiguator_batch_id"]),
        disambiguator_checksum=str(lin_raw["disambiguator_checksum"]),
        rewrite_pack_batch_id=str(lin_raw["rewrite_pack_batch_id"]),
        rewrite_pack_checksum=str(lin_raw["rewrite_pack_checksum"]),
        itinerary_valid=bool(lin_raw["itinerary_valid"]),
        lineage_consistent=bool(lin_raw["lineage_consistent"]),
        modules_participating=tuple(lin_raw.get("modules_participating", ())),
    )
    return ParseTraceRecord(
        trace_id=str(row["trace_id"]),
        raw_query=str(row["raw_query"]),
        locale=str(row["locale"]),
        policy_profile=str(row["policy_profile"]),
        batch_id=str(row["batch_id"]),
        lexicon_checksum=str(row["lexicon_checksum"]),
        cache_status=str(row["cache_status"]),
        ood_rejected=bool(row["ood_rejected"]),
        top_confidence=float(row["top_confidence"]),
        lineage=lineage,
        pack_snapshot=json.loads(str(row["pack_json"])),
        created_at=str(row["created_at"]),
    )


def query_trace_records(
    vault: GeoVault,
    batch_id: str | None = None,
    ood_only: bool = False,
    limit: int = 50,
) -> list[ParseTraceRecord]:
    """Query persisted parse traces with optional batch and OOD filters."""
    clauses: list[str] = []
    params: list[Any] = []
    if batch_id:
        clauses.append("batch_id = ?")
        params.append(batch_id)
    if ood_only:
        clauses.append("ood_rejected = 1")

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    safe_limit = max(1, min(500, int(limit)))
    params.append(safe_limit)

    with vault.read_connection() as conn:
        rows = conn.execute(
            f"SELECT * FROM intent_parse_traces {where_sql} ORDER BY rowid DESC LIMIT ?",
            tuple(params),
        ).fetchall()
    return [_row_to_trace(row) for row in rows]


def query_audit_events(vault: GeoVault, limit: int = 50) -> list[RollbackAuditEntry]:
    """Return hotload and rollback audit events in reverse chronological order."""
    safe_limit = max(1, min(500, int(limit)))
    with vault.read_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM lexicon_audit_events ORDER BY audit_id DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()
    return [
        RollbackAuditEntry(
            audit_id=int(r["audit_id"]),
            event_type=str(r["event_type"]),
            previous_batch_id=str(r["previous_batch_id"]) if r["previous_batch_id"] is not None else None,
            active_batch_id=str(r["active_batch_id"]),
            active_checksum=str(r["active_checksum"]),
            invalidated_cache_entries=int(r["invalidated_cache_entries"]),
            operator_note=str(r["operator_note"]),
            recorded_at=str(r["recorded_at"]),
        )
        for r in rows
    ]


def compute_batch_impact_summaries(vault: GeoVault) -> list[BatchImpactSummary]:
    """Aggregate trace counts, OOD rates, cache hits, and lineage consistency per batch."""
    with vault.read_connection() as conn:
        rows = conn.execute(
            """
            SELECT batch_id, ood_rejected, cache_status, top_confidence, lineage_json
            FROM intent_parse_traces
            ORDER BY batch_id ASC
            """
        ).fetchall()

    buckets: dict[str, dict[str, Any]] = {}
    for r in rows:
        bid = str(r["batch_id"])
        acc = buckets.setdefault(
            bid,
            {"total": 0, "ood": 0, "hits": 0, "conf_sum": 0.0, "consistent": 0},
        )
        acc["total"] += 1
        acc["ood"] += 1 if int(r["ood_rejected"]) else 0
        acc["hits"] += 1 if str(r["cache_status"]) == "HIT" else 0
        acc["conf_sum"] += float(r["top_confidence"])
        lin = json.loads(str(r["lineage_json"]))
        if lin.get("lineage_consistent"):
            acc["consistent"] += 1

    summaries: list[BatchImpactSummary] = []
    for bid in sorted(buckets.keys()):
        acc = buckets[bid]
        mean_conf = acc["conf_sum"] / max(1, acc["total"])
        summaries.append(
            BatchImpactSummary(
                batch_id=bid,
                total_traces=acc["total"],
                ood_rejected_count=acc["ood"],
                cache_hit_count=acc["hits"],
                mean_top_confidence=mean_conf,
                consistent_lineage_count=acc["consistent"],
            )
        )
    return summaries
