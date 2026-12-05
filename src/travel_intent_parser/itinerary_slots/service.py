"""Service facade for travel itinerary slot extraction and policy checking."""

from __future__ import annotations

from typing import Any

from travel_intent_parser.itinerary_slots.constraint_parser import (
    assemble_structured_itinerary,
)
from travel_intent_parser.itinerary_slots.contracts import (
    PolicyCapConfig,
    StructuredItinerary,
)
from travel_intent_parser.landmark_disambiguator.contracts import DisambiguationDecision
from travel_intent_parser.multilang_segmenter.contracts import SegmentationResult
from travel_intent_parser.spell_rectifier.contracts import RectificationReport


class ItinerarySlotsService:
    """Parses structured departure/destination/date/hotel/budget slots and validates policy."""

    def __init__(self, policy_config: PolicyCapConfig | None = None) -> None:
        self._policy_config = policy_config or PolicyCapConfig()

    @property
    def policy_config(self) -> PolicyCapConfig:
        return self._policy_config

    def parse_slots(
        self,
        segmentation: SegmentationResult,
        rectification: RectificationReport,
        decision: DisambiguationDecision,
        policy_profile: str = "corp_standard_2026",
    ) -> StructuredItinerary:
        """Build a validated StructuredItinerary from upstream parse artifacts."""
        _ = rectification.batch_id
        return assemble_structured_itinerary(
            segmentation=segmentation,
            decision=decision,
            policy_profile=policy_profile,
            policy_config=self._policy_config,
        )

    def is_cross_border_trip(self, itinerary: StructuredItinerary) -> bool:
        """Return True if origin and destination/stay span different countries or non-CN cities."""
        countries: set[str] = set()
        for ep in (itinerary.origin, itinerary.destination, itinerary.lodging.stay_anchor):
            if ep is not None and ep.country_code:
                countries.add(ep.country_code.upper())
        if len(countries) > 1:
            return True
        return any(code != "CN" for code in countries)

    def extract_booking_constraints(self, itinerary: StructuredItinerary) -> dict[str, Any]:
        """Project structured itinerary slots into downstream flight/hotel filter constraints."""
        constraints: dict[str, Any] = {
            "cross_border": self.is_cross_border_trip(itinerary),
            "intent_modes": list(itinerary.intent_modes),
            "origin_city": itinerary.origin.city_code if itinerary.origin else None,
            "destination_city": itinerary.destination.city_code if itinerary.destination else None,
            "depart_date": itinerary.dates.depart_date,
            "return_date": itinerary.dates.return_date,
            "nights": itinerary.dates.nights,
        }
        if itinerary.lodging.wants_hotel:
            constraints["hotel_filter"] = {
                "anchor_id": itinerary.lodging.stay_anchor.canonical_id if itinerary.lodging.stay_anchor else None,
                "min_star": itinerary.lodging.star_rating,
                "max_rate_cny": itinerary.budget.normalized_cny or itinerary.budget.policy_cap_cny,
                "policy_cap_cny": itinerary.budget.policy_cap_cny,
                "within_policy": itinerary.budget.within_policy,
            }
        return constraints

    def summarize_policy_compliance(self, itinerary: StructuredItinerary) -> dict[str, Any]:
        """Return compact corporate compliance breakdown for downstream booking gateways."""
        errors = [issue.code for issue in itinerary.validation_issues if issue.severity == "error"]
        warnings = [issue.code for issue in itinerary.validation_issues if issue.severity == "warning"]
        return {
            "policy_profile": itinerary.policy_profile,
            "bookable": itinerary.valid,
            "cross_border": self.is_cross_border_trip(itinerary),
            "within_budget_cap": itinerary.budget.within_policy,
            "error_codes": errors,
            "warning_codes": warnings,
            "intent_modes": list(itinerary.intent_modes),
        }
