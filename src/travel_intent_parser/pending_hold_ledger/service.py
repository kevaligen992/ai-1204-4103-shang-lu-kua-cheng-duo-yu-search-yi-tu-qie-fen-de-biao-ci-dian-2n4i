"""Service facade for the pending-confirmation hold ledger (M9)."""

from __future__ import annotations

from typing import Any

from travel_intent_parser.core.geo_vault import GeoVault
from travel_intent_parser.cross_city_arbitration.contracts import CrossCityArbitration
from travel_intent_parser.pending_hold_ledger import hold_ledger
from travel_intent_parser.pending_hold_ledger.contracts import (
    HOLD_STATUS_CANCELLED,
    HOLD_STATUS_CONFIRMED,
    HOLD_STATUS_OPEN,
    HOLD_STATUS_RELEASED,
    PendingHoldRecord,
)


class PendingHoldLedgerService:
    """Persists and resolves cross-city arbitration holds with retry idempotency."""

    def __init__(self, vault: GeoVault) -> None:
        self._vault = vault

    def register_from_arbitration(
        self,
        *,
        raw_query: str,
        locale: str,
        policy_profile: str,
        arbitration: CrossCityArbitration,
        trace_id: str,
    ) -> tuple[PendingHoldRecord, bool]:
        """Idempotently persist a hold for a PENDING/BLOCKED arbitration verdict."""
        return hold_ledger.insert_hold_if_absent(
            self._vault,
            raw_query=raw_query,
            locale=locale,
            policy_profile=policy_profile,
            verdict=arbitration.verdict,
            rationale=arbitration.rationale,
            flight_city=arbitration.flight_city,
            hotel_city=arbitration.hotel_city,
            batch_id=arbitration.batch_id,
            lexicon_checksum=arbitration.lexicon_checksum,
            trace_id=trace_id,
            arbitration_snapshot=arbitration.to_dict(),
        )

    def find_existing(
        self,
        *,
        raw_query: str,
        locale: str,
        policy_profile: str,
        batch_id: str,
        lexicon_checksum: str,
    ) -> PendingHoldRecord | None:
        """Look up a hold for an identical retry without creating a new record."""
        key = hold_ledger.build_idempotency_key(
            raw_query=raw_query,
            locale=locale,
            policy_profile=policy_profile,
            batch_id=batch_id,
            lexicon_checksum=lexicon_checksum,
        )
        return hold_ledger.get_hold_by_key(self._vault, key)

    def get(self, hold_id: str) -> PendingHoldRecord | None:
        return hold_ledger.get_hold(self._vault, hold_id)

    def list_holds(
        self,
        status: str | None = None,
        batch_id: str | None = None,
        limit: int = 50,
    ) -> list[PendingHoldRecord]:
        return hold_ledger.list_holds(
            self._vault, status=status, batch_id=batch_id, limit=limit
        )

    def confirm(
        self,
        hold_id: str,
        *,
        confirmation_batch_id: str,
        operator_note: str,
    ) -> PendingHoldRecord:
        """Explicitly confirm an OPEN hold; never invoked automatically by hotload."""
        return hold_ledger.confirm_hold(
            self._vault,
            hold_id=hold_id,
            confirmation_batch_id=confirmation_batch_id,
            operator_note=operator_note,
            target_status=HOLD_STATUS_CONFIRMED,
        )

    def release(
        self,
        hold_id: str,
        *,
        confirmation_batch_id: str,
        operator_note: str,
    ) -> PendingHoldRecord:
        """Explicitly release/cancel an OPEN hold without placing an order."""
        target = HOLD_STATUS_RELEASED if operator_note else HOLD_STATUS_CANCELLED
        return hold_ledger.confirm_hold(
            self._vault,
            hold_id=hold_id,
            confirmation_batch_id=confirmation_batch_id,
            operator_note=operator_note,
            target_status=target,
        )

    def open_count(self) -> int:
        return hold_ledger.count_open_holds(self._vault)

    def health_summary(self) -> dict[str, Any]:
        open_holds = self.list_holds(status=HOLD_STATUS_OPEN, limit=500)
        return {
            "open_hold_count": len(open_holds),
            "open_hold_ids": [item.hold_id for item in open_holds],
        }
