"""SQLite WAL persistence for pending-confirmation hold orders (M9).

Idempotency contract:
* The unique ``idempotency_key`` binds (normalized query, locale, policy,
  lexicon batch_id, checksum). Re-parsing the identical query under the same
  active batch therefore returns the original hold instead of inserting a new one.
* OPEN holds are never touched by hotload/rollback; the active batch is only
  stamped at explicit confirmation time.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from typing import Any

from travel_intent_parser.core.geo_vault import (
    GeoVault,
    HoldConfirmationError,
    QueryValidationError,
    utc_now_iso,
)
from travel_intent_parser.cross_city_arbitration.contracts import (
    VERDICT_BLOCKED_AMBIGUOUS,
    VERDICT_PENDING_CONFIRMATION,
)
from travel_intent_parser.pending_hold_ledger.contracts import (
    HOLD_STATUS_CANCELLED,
    HOLD_STATUS_CONFIRMED,
    HOLD_STATUS_OPEN,
    HOLD_STATUS_RELEASED,
    PendingHoldRecord,
    REASON_BLOCKED_AMBIGUOUS,
    REASON_PENDING_CONFIRMATION,
)

_VERDICT_REASON_MAP = {
    VERDICT_PENDING_CONFIRMATION: REASON_PENDING_CONFIRMATION,
    VERDICT_BLOCKED_AMBIGUOUS: REASON_BLOCKED_AMBIGUOUS,
}
_TERMINAL_STATUSES = frozenset(
    {HOLD_STATUS_CONFIRMED, HOLD_STATUS_RELEASED, HOLD_STATUS_CANCELLED}
)


def build_idempotency_key(
    raw_query: str,
    locale: str,
    policy_profile: str,
    batch_id: str,
    lexicon_checksum: str,
) -> str:
    """Compute the deterministic hold dedup key bound to query and lexicon version."""
    normalized = " ".join(raw_query.strip().lower().split())
    material = (
        f"{normalized}|{locale.lower()}|{policy_profile.lower()}|{batch_id}|{lexicon_checksum}"
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def verdict_reason_code(verdict: str) -> str:
    """Map an M8 hold verdict to its stable ledger reason code."""
    try:
        return _VERDICT_REASON_MAP[verdict]
    except KeyError as exc:  # pragma: no cover - guarded by service callers
        raise QueryValidationError(f"Verdict {verdict} does not require a hold record") from exc


def _row_to_record(row: sqlite3.Row) -> PendingHoldRecord:
    return PendingHoldRecord(
        hold_id=str(row["hold_id"]),
        idempotency_key=str(row["idempotency_key"]),
        raw_query=str(row["raw_query"]),
        locale=str(row["locale"]),
        policy_profile=str(row["policy_profile"]),
        verdict=str(row["verdict"]),
        reason_code=str(row["reason_code"]),
        rationale=str(row["rationale"]),
        flight_city=str(row["flight_city"]) if row["flight_city"] is not None else None,
        hotel_city=str(row["hotel_city"]) if row["hotel_city"] is not None else None,
        batch_id=str(row["batch_id"]),
        lexicon_checksum=str(row["lexicon_checksum"]),
        trace_id=str(row["trace_id"]),
        arbitration_snapshot=json.loads(str(row["arbitration_json"])),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        confirmed_at=str(row["confirmed_at"]) if row["confirmed_at"] is not None else None,
        confirmation_batch_id=(
            str(row["confirmation_batch_id"]) if row["confirmation_batch_id"] is not None else None
        ),
        operator_note=str(row["operator_note"]) if row["operator_note"] is not None else None,
    )


def insert_hold_if_absent(
    vault: GeoVault,
    *,
    raw_query: str,
    locale: str,
    policy_profile: str,
    verdict: str,
    rationale: str,
    flight_city: str | None,
    hotel_city: str | None,
    batch_id: str,
    lexicon_checksum: str,
    trace_id: str,
    arbitration_snapshot: dict[str, Any],
) -> tuple[PendingHoldRecord, bool]:
    """Insert a hold idempotently; return (record, created_now).

    A second call with the same idempotency key returns the previously persisted
    record untouched, so retrying the same query never creates a duplicate hold.
    """
    key = build_idempotency_key(raw_query, locale, policy_profile, batch_id, lexicon_checksum)
    reason_code = verdict_reason_code(verdict)
    now = utc_now_iso()
    hold_id = f"hold_{uuid.uuid4().hex[:16]}"

    with vault.transaction() as conn:
        existing = conn.execute(
            "SELECT * FROM pending_confirmation_orders WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        if existing is not None:
            return _row_to_record(existing), False

        conn.execute(
            """
            INSERT INTO pending_confirmation_orders (
                hold_id, idempotency_key, raw_query, locale, policy_profile,
                verdict, reason_code, rationale, flight_city, hotel_city,
                batch_id, lexicon_checksum, trace_id, arbitration_json,
                status, created_at, confirmed_at, confirmation_batch_id, operator_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)
            """,
            (
                hold_id,
                key,
                raw_query,
                locale,
                policy_profile,
                verdict,
                reason_code,
                rationale,
                flight_city,
                hotel_city,
                batch_id,
                lexicon_checksum,
                trace_id,
                json.dumps(arbitration_snapshot, ensure_ascii=False),
                HOLD_STATUS_OPEN,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM pending_confirmation_orders WHERE hold_id = ?",
            (hold_id,),
        ).fetchone()
        return _row_to_record(row), True


def get_hold(vault: GeoVault, hold_id: str) -> PendingHoldRecord | None:
    """Fetch a single hold by its primary identifier."""
    with vault.read_connection() as conn:
        row = conn.execute(
            "SELECT * FROM pending_confirmation_orders WHERE hold_id = ?",
            (hold_id,),
        ).fetchone()
        return _row_to_record(row) if row is not None else None


def get_hold_by_key(vault: GeoVault, idempotency_key: str) -> PendingHoldRecord | None:
    """Fetch a hold by idempotency key (used for retry dedup)."""
    with vault.read_connection() as conn:
        row = conn.execute(
            "SELECT * FROM pending_confirmation_orders WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        return _row_to_record(row) if row is not None else None


def list_holds(
    vault: GeoVault,
    *,
    status: str | None = None,
    batch_id: str | None = None,
    limit: int = 50,
) -> list[PendingHoldRecord]:
    """List holds newest-first with optional status and batch filters."""
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if batch_id:
        clauses.append("batch_id = ?")
        params.append(batch_id)
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    safe_limit = max(1, min(500, int(limit)))
    params.append(safe_limit)
    with vault.read_connection() as conn:
        rows = conn.execute(
            f"SELECT * FROM pending_confirmation_orders {where_sql} "
            "ORDER BY rowid DESC LIMIT ?",
            tuple(params),
        ).fetchall()
    return [_row_to_record(row) for row in rows]


def confirm_hold(
    vault: GeoVault,
    *,
    hold_id: str,
    confirmation_batch_id: str,
    operator_note: str,
    target_status: str = HOLD_STATUS_CONFIRMED,
) -> PendingHoldRecord:
    """Explicitly resolve an OPEN hold, stamping the batch active at confirmation.

    Only an explicit operator action can release a hold. Because the hold is
    version-pinned, a hotload/rollback can never confirm it automatically; the
    confirmation batch is recorded for audit even when it differs from the
    hold's creation batch.
    """
    if target_status not in _TERMINAL_STATUSES:
        raise QueryValidationError(
            f"Unsupported hold target status {target_status}; "
            f"expected one of {sorted(_TERMINAL_STATUSES)}"
        )
    now = utc_now_iso()
    with vault.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM pending_confirmation_orders WHERE hold_id = ?",
            (hold_id,),
        ).fetchone()
        if row is None:
            raise HoldConfirmationError(f"Pending hold not found: {hold_id}")
        if str(row["status"]) != HOLD_STATUS_OPEN:
            raise HoldConfirmationError(
                f"Hold {hold_id} is already in terminal status {row['status']}; "
                "re-confirmation is not allowed"
            )
        conn.execute(
            """
            UPDATE pending_confirmation_orders
            SET status = ?, confirmed_at = ?, confirmation_batch_id = ?, operator_note = ?
            WHERE hold_id = ?
            """,
            (target_status, now, confirmation_batch_id, operator_note, hold_id),
        )
        updated = conn.execute(
            "SELECT * FROM pending_confirmation_orders WHERE hold_id = ?",
            (hold_id,),
        ).fetchone()
        return _row_to_record(updated)


def count_open_holds(vault: GeoVault) -> int:
    """Return the number of currently OPEN holds for health diagnostics."""
    with vault.read_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(1) AS n FROM pending_confirmation_orders WHERE status = ?",
            (HOLD_STATUS_OPEN,),
        ).fetchone()
        return int(row["n"])
