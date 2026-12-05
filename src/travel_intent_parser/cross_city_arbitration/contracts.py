"""Public data contracts for cross-city flight/hotel consistency arbitration (M8).

The arbitration stage runs *after* M4 disambiguation and M5 slot extraction. It
never rewrites the immutable itinerary or rewrite pack; instead it emits a
verdict plus the exact evidence basis that downstream booking gateways must use
when deciding whether an order can be placed automatically.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# --- Verdict codes ---------------------------------------------------------
# Same city (or only one geo side present): no conflict, normal booking.
VERDICT_CONSISTENT = "CONSISTENT"
# Explicit, independently confirmable stay evidence wins: keep hotel city.
VERDICT_HOTEL_CITY_AUTHORITATIVE = "HOTEL_CITY_AUTHORITATIVE"
# Hotel side only mirrors the flight destination: flight landing city wins.
VERDICT_FLIGHT_CITY_AUTHORITATIVE = "FLIGHT_CITY_AUTHORITATIVE"
# Conflict exists but the itinerary cannot confirm which city the stay is in.
VERDICT_PENDING_CONFIRMATION = "PENDING_CONFIRMATION"
# A landmark remains ambiguous across cities and the itinerary cannot resolve it:
# automatic ordering must be blocked until a human/upstream caller confirms.
VERDICT_BLOCKED_AMBIGUOUS = "BLOCKED_AMBIGUOUS"
# OOD-gated query: no arbitration possible, ordering already blocked upstream.
VERDICT_OOD_BLOCKED = "OOD_BLOCKED"

# Verdict states that must never be auto-booked and require a persisted hold.
HOLD_VERDICTS = frozenset({VERDICT_PENDING_CONFIRMATION, VERDICT_BLOCKED_AMBIGUOUS})

# --- Evidence codes --------------------------------------------------------
# Flight / transport side
EVIDENCE_FLIGHT_DESTINATION = "FLIGHT_DESTINATION"
EVIDENCE_FLIGHT_NUMBER = "FLIGHT_NUMBER"
EVIDENCE_RAIL_ARRIVAL = "RAIL_ARRIVAL"
# Stay / hotel side
EVIDENCE_EXPLICIT_STAY_ANCHOR = "EXPLICIT_STAY_ANCHOR"
EVIDENCE_GROUND_TRANSFER_LEG = "GROUND_TRANSFER_LEG"
EVIDENCE_MULTI_NIGHT_STAY = "MULTI_NIGHT_STAY"
EVIDENCE_HOTEL_NAMED_CITY = "HOTEL_NAMED_CITY"
EVIDENCE_STAY_ANCHOR_FALLBACK = "STAY_ANCHOR_FALLBACK"
# Blocking evidence
EVIDENCE_MULTI_CITY_AMBIGUITY = "MULTI_CITY_AMBIGUITY"
EVIDENCE_OOD_REJECTION = "OOD_REJECTION"


@dataclass(frozen=True)
class ArbitrationEvidence:
    """Single confirmable fact used to justify the cross-city verdict.

    ``strength`` is a coarse weight (0.0..1.0) used only to rank evidence
    classes; the verdict is decided by explicit rules, not a learned score.
    """

    code: str
    strength: float
    description: str
    city_code: str | None = None
    canonical_id: str | None = None
    surface: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "strength": round(self.strength, 4),
            "description": self.description,
            "city_code": self.city_code,
            "canonical_id": self.canonical_id,
            "surface": self.surface,
        }


@dataclass(frozen=True)
class HotelFilterDirective:
    """Binding instruction for the downstream hotel-search vertical.

    The original M6 rewrite pack remains untouched; booking gateways must honor
    this directive (carried beside the pack) instead of trusting a stale hotel
    clause when flight and hotel cities disagree.
    """

    action: str  # "APPLY_HOTEL_CITY" | "APPLY_FLIGHT_CITY" | "HOLD" | "BLOCK" | "AS_PACK"
    city_code: str | None
    anchor_id: str | None
    reason: str
    split_order_allowed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "city_code": self.city_code,
            "anchor_id": self.anchor_id,
            "reason": self.reason,
            "split_order_allowed": self.split_order_allowed,
        }


@dataclass(frozen=True)
class CrossCityArbitration:
    """Final cross-city consistency ruling with full audit trail of the basis."""

    verdict: str
    bookable: bool
    flight_city: str | None
    hotel_city: str | None
    anchor_city: str | None
    evidence: tuple[ArbitrationEvidence, ...]
    hotel_directive: HotelFilterDirective
    rationale: str
    ambiguous_mentions: tuple[str, ...] = field(default_factory=tuple)
    batch_id: str = ""
    lexicon_checksum: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "bookable": self.bookable,
            "flight_city": self.flight_city,
            "hotel_city": self.hotel_city,
            "anchor_city": self.anchor_city,
            "evidence": [item.to_dict() for item in self.evidence],
            "hotel_directive": self.hotel_directive.to_dict(),
            "rationale": self.rationale,
            "ambiguous_mentions": list(self.ambiguous_mentions),
            "batch_id": self.batch_id,
            "lexicon_checksum": self.lexicon_checksum,
        }
