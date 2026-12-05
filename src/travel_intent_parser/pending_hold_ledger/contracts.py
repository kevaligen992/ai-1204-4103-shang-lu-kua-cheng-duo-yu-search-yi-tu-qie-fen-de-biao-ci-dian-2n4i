"""Public data contracts for pending-confirmation hold orders (M9)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Lifecycle states
HOLD_STATUS_OPEN = "OPEN"
HOLD_STATUS_CONFIRMED = "CONFIRMED"
HOLD_STATUS_RELEASED = "RELEASED"
HOLD_STATUS_CANCELLED = "CANCELLED"

# Reason codes mirror the M8 verdicts that require a persisted hold
REASON_PENDING_CONFIRMATION = "CROSS_CITY_PENDING_CONFIRMATION"
REASON_BLOCKED_AMBIGUOUS = "MULTI_CITY_AMBIGUOUS_LANDMARK"


@dataclass(frozen=True)
class PendingHoldRecord:
    """A held order awaiting manual confirmation before any booking can proceed.

    The record is permanently bound to the lexicon batch/checksum active at hold
    creation time. A later hotload or rollback never mutates an OPEN record, and
    re-parsing the same query returns the existing record instead of creating a
    duplicate (idempotent on ``idempotency_key``).
    """

    hold_id: str
    idempotency_key: str
    raw_query: str
    locale: str
    policy_profile: str
    verdict: str
    reason_code: str
    rationale: str
    flight_city: str | None
    hotel_city: str | None
    batch_id: str
    lexicon_checksum: str
    trace_id: str
    arbitration_snapshot: dict[str, Any] = field(default_factory=dict)
    status: str = HOLD_STATUS_OPEN
    created_at: str = ""
    confirmed_at: str | None = None
    confirmation_batch_id: str | None = None
    operator_note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hold_id": self.hold_id,
            "idempotency_key": self.idempotency_key,
            "raw_query": self.raw_query,
            "locale": self.locale,
            "policy_profile": self.policy_profile,
            "verdict": self.verdict,
            "reason_code": self.reason_code,
            "rationale": self.rationale,
            "flight_city": self.flight_city,
            "hotel_city": self.hotel_city,
            "batch_id": self.batch_id,
            "lexicon_checksum": self.lexicon_checksum,
            "trace_id": self.trace_id,
            "arbitration": dict(self.arbitration_snapshot),
            "status": self.status,
            "created_at": self.created_at,
            "confirmed_at": self.confirmed_at,
            "confirmation_batch_id": self.confirmation_batch_id,
            "operator_note": self.operator_note,
        }
