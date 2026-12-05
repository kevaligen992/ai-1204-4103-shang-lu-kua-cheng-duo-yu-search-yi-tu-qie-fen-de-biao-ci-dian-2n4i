"""M8 cross-city flight-versus-hotel consistency arbitration package."""

from travel_intent_parser.cross_city_arbitration.contracts import (
    ArbitrationEvidence,
    CrossCityArbitration,
    HotelFilterDirective,
)
from travel_intent_parser.cross_city_arbitration.service import CrossCityArbitrationService

__all__ = [
    "ArbitrationEvidence",
    "CrossCityArbitration",
    "HotelFilterDirective",
    "CrossCityArbitrationService",
]
