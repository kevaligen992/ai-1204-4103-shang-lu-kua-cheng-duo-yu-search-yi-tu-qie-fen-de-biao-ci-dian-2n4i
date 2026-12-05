"""Public data contracts for structured travel itinerary slots and policy validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PolicyCapConfig:
    """Corporate lodging cap policy thresholds grouped by city tier."""

    tier1_hotel_cny: float = 850.0
    tier2_hotel_cny: float = 600.0
    intl_hotel_cny: float = 1600.0
    default_hotel_cny: float = 700.0
    tier1_cities: tuple[str, ...] = ("SH", "BJ", "SZ", "GZ")
    intl_cities: tuple[str, ...] = ("TYO", "OSA", "SIN", "SJC")
    reference_date: str = "2026-06-15"

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None, reference_date: str = "2026-06-15") -> PolicyCapConfig:
        if not raw:
            return cls(reference_date=reference_date)
        return cls(
            tier1_hotel_cny=float(raw.get("tier1_hotel_cny", 850.0)),
            tier2_hotel_cny=float(raw.get("tier2_hotel_cny", 600.0)),
            intl_hotel_cny=float(raw.get("intl_hotel_cny", 1600.0)),
            default_hotel_cny=float(raw.get("default_hotel_cny", 700.0)),
            tier1_cities=tuple(str(c).upper() for c in raw.get("tier1_cities", ["SH", "BJ", "SZ", "GZ"])),
            intl_cities=tuple(str(c).upper() for c in raw.get("intl_cities", ["TYO", "OSA", "SIN", "SJC"])),
            reference_date=reference_date,
        )


@dataclass(frozen=True)
class LegEndpoint:
    """Normalized departure, arrival, or stay landmark endpoint."""

    canonical_id: str
    canonical_name: str
    city_code: str
    country_code: str
    entity_type: str
    iata_code: str
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_id": self.canonical_id,
            "canonical_name": self.canonical_name,
            "city_code": self.city_code,
            "country_code": self.country_code,
            "entity_type": self.entity_type,
            "iata_code": self.iata_code,
            "confidence": round(self.confidence, 6),
        }


@dataclass(frozen=True)
class DateWindowSlot:
    """Travel departure/check-in and return/check-out date window."""

    depart_date: str | None = None
    return_date: str | None = None
    nights: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "depart_date": self.depart_date,
            "return_date": self.return_date,
            "nights": self.nights,
        }


@dataclass(frozen=True)
class BudgetCapSlot:
    """Parsed user budget cap normalized into CNY along with corporate policy cap."""

    requested_amount: float | None = None
    currency: str = "CNY"
    normalized_cny: float | None = None
    policy_cap_cny: float | None = None
    within_policy: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_amount": self.requested_amount,
            "currency": self.currency,
            "normalized_cny": self.normalized_cny,
            "policy_cap_cny": self.policy_cap_cny,
            "within_policy": self.within_policy,
        }


@dataclass(frozen=True)
class LodgingPreferenceSlot:
    """Hotel star rating, stay landmark anchor, and lodging intent flag."""

    wants_hotel: bool = False
    star_rating: int | None = None
    stay_anchor: LegEndpoint | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "wants_hotel": self.wants_hotel,
            "star_rating": self.star_rating,
            "stay_anchor": self.stay_anchor.to_dict() if self.stay_anchor else None,
        }


@dataclass(frozen=True)
class SlotValidationIssue:
    """Single policy or structural constraint violation discovered on parsed slots."""

    code: str
    severity: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "severity": self.severity, "message": self.message}


@dataclass(frozen=True)
class StructuredItinerary:
    """Complete structured corporate travel slot frame with validation findings."""

    intent_modes: tuple[str, ...]
    origin: LegEndpoint | None
    destination: LegEndpoint | None
    dates: DateWindowSlot
    lodging: LodgingPreferenceSlot
    budget: BudgetCapSlot
    flight_numbers: tuple[str, ...] = field(default_factory=tuple)
    policy_profile: str = "corp_standard_2026"
    validation_issues: tuple[SlotValidationIssue, ...] = field(default_factory=tuple)
    valid: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent_modes": list(self.intent_modes),
            "origin": self.origin.to_dict() if self.origin else None,
            "destination": self.destination.to_dict() if self.destination else None,
            "dates": self.dates.to_dict(),
            "lodging": self.lodging.to_dict(),
            "budget": self.budget.to_dict(),
            "flight_numbers": list(self.flight_numbers),
            "policy_profile": self.policy_profile,
            "valid": self.valid,
            "validation_issues": [issue.to_dict() for issue in self.validation_issues],
        }
