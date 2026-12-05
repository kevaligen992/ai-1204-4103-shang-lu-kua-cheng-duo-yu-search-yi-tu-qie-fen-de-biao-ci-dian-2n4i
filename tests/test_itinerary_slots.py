"""Unit tests for structured travel itinerary slot parser & policy validator (M5)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travel_intent_parser.core.geo_vault import GeoVault
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService
from travel_intent_parser.itinerary_slots.contracts import PolicyCapConfig
from travel_intent_parser.itinerary_slots.service import ItinerarySlotsService
from travel_intent_parser.landmark_disambiguator.service import LandmarkDisambiguatorService
from travel_intent_parser.multilang_segmenter.service import MultilangSegmenterService
from travel_intent_parser.spell_rectifier.service import SpellRectifierService

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestItinerarySlots(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_slots_")
        vault = GeoVault(Path(self._tmp.name) / "slots.sqlite3")
        self.lexicon = GeoLexiconHotloadService(vault)
        self.lexicon.hotload_from_file(PROJECT_ROOT / "sample_data" / "geo_lexicon_v1.json")
        self.segmenter = MultilangSegmenterService()
        self.rectifier = SpellRectifierService(self.lexicon)
        self.disambiguator = LandmarkDisambiguatorService(self.lexicon)
        self.slots = ItinerarySlotsService(PolicyCapConfig())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_pipeline(self, query: str, locale: str = "zh-CN", policy: str = "corp_standard_2026"):
        seg = self.segmenter.segment_text(query, locale=locale, policy_profile=policy)
        rect = self.rectifier.rectify(seg)
        dec = self.disambiguator.disambiguate(seg, rect)
        return self.slots.parse_slots(seg, rect, dec, policy_profile=policy)

    def test_multileg_flight_and_hotel_slots_parsed_cleanly(self) -> None:
        """Origin, destination, date, stay anchor, star rating, and policy cap extract accurately."""
        itinerary = self._run_pipeline("从上海虹桥飞东京羽田 2026-06-20 住新宿四星酒店 1200元以内")
        self.assertTrue(itinerary.valid)
        self.assertEqual(itinerary.origin.canonical_id, "AIR_SHA")
        self.assertEqual(itinerary.destination.canonical_id, "AIR_HND")
        self.assertEqual(itinerary.dates.depart_date, "2026-06-20")
        self.assertTrue(itinerary.lodging.wants_hotel)
        self.assertEqual(itinerary.lodging.star_rating, 4)
        self.assertEqual(itinerary.lodging.stay_anchor.canonical_id, "LM_TYO_SHINJUKU")
        self.assertTrue(itinerary.budget.within_policy)
        self.assertTrue(self.slots.is_cross_border_trip(itinerary))

    def test_english_nights_usd_conversion_and_booking_constraints(self) -> None:
        """English query with nights and USD cap computes return date and CNY conversion."""
        itinerary = self._run_pipeline("PVG to HND 2026-07-02 2 nights shinjuku 4-star hotel $200", locale="en-US")
        self.assertTrue(itinerary.valid)
        self.assertEqual(itinerary.dates.depart_date, "2026-07-02")
        self.assertEqual(itinerary.dates.return_date, "2026-07-04")
        self.assertEqual(itinerary.dates.nights, 2)
        self.assertAlmostEqual(itinerary.budget.normalized_cny, 1440.0, places=1)
        self.assertTrue(itinerary.budget.within_policy)
        constraints = self.slots.extract_booking_constraints(itinerary)
        self.assertTrue(constraints["cross_border"])
        self.assertEqual(constraints["hotel_filter"]["min_star"], 4)

    def test_return_before_departure_and_policy_overcap_flagged(self) -> None:
        """Inverted return date triggers error; domestic over-cap and 5-star trigger warnings."""
        itinerary = self._run_pipeline("从北京首都到上海浦东 2026-06-25 至 2026-06-22 五星酒店 1500元")
        self.assertFalse(itinerary.valid)
        codes = {issue.code for issue in itinerary.validation_issues}
        self.assertIn("RETURN_BEFORE_DEPARTURE", codes)
        self.assertIn("HOTEL_POLICY_CAP_EXCEEDED", codes)
        self.assertIn("FIVE_STAR_APPROVAL_REQUIRED", codes)
        self.assertFalse(itinerary.budget.within_policy)

    def test_japanese_directional_markers_assign_origin_and_destination(self) -> None:
        """Japanese から/まで markers correctly bind origin and destination endpoints."""
        itinerary = self._run_pipeline("北京首都から羽田空港まで 2026-06-25 ホテル 4星 1400元", locale="ja-JP")
        self.assertTrue(itinerary.valid)
        self.assertEqual(itinerary.origin.canonical_id, "AIR_PEK")
        self.assertEqual(itinerary.destination.canonical_id, "AIR_HND")
        self.assertIn("flight", itinerary.intent_modes)
        self.assertIn("hotel", itinerary.intent_modes)

    def test_ood_decision_blocks_bookable_slots(self) -> None:
        """OOD rejected query produces invalid itinerary with OOD_QUERY_BLOCKED issue."""
        itinerary = self._run_pipeline("如何修复Python内存泄漏和SQLite锁表")
        self.assertFalse(itinerary.valid)
        summary = self.slots.summarize_policy_compliance(itinerary)
        self.assertFalse(summary["bookable"])
        self.assertIn("OOD_QUERY_BLOCKED", summary["error_codes"])


if __name__ == "__main__":
    unittest.main()
