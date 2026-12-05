"""Unit tests for M8 cross-city flight-versus-hotel consistency arbitration."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travel_intent_parser.core.geo_vault import GeoVault
from travel_intent_parser.cross_city_arbitration.contracts import (
    EVIDENCE_EXPLICIT_STAY_ANCHOR,
    EVIDENCE_FLIGHT_DESTINATION,
    EVIDENCE_GROUND_TRANSFER_LEG,
    EVIDENCE_MULTI_CITY_AMBIGUITY,
    EVIDENCE_MULTI_NIGHT_STAY,
    EVIDENCE_OOD_REJECTION,
    EVIDENCE_STAY_ANCHOR_FALLBACK,
    VERDICT_BLOCKED_AMBIGUOUS,
    VERDICT_CONSISTENT,
    VERDICT_FLIGHT_CITY_AUTHORITATIVE,
    VERDICT_HOTEL_CITY_AUTHORITATIVE,
    VERDICT_OOD_BLOCKED,
    VERDICT_PENDING_CONFIRMATION,
)
from travel_intent_parser.cross_city_arbitration.service import CrossCityArbitrationService
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService
from travel_intent_parser.landmark_disambiguator.service import LandmarkDisambiguatorService
from travel_intent_parser.multilang_segmenter.service import MultilangSegmenterService
from travel_intent_parser.spell_rectifier.service import SpellRectifierService
from travel_intent_parser.itinerary_slots.service import ItinerarySlotsService

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestCrossCityArbitration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_arbitration_")
        vault = GeoVault(Path(self._tmp.name) / "arbitration.sqlite3")
        self.lexicon = GeoLexiconHotloadService(vault)
        self.lexicon.hotload_from_file(PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json")
        self.segmenter = MultilangSegmenterService()
        self.rectifier = SpellRectifierService(self.lexicon)
        self.disambiguator = LandmarkDisambiguatorService(self.lexicon)
        self.slots = ItinerarySlotsService()
        self.arbitrator = CrossCityArbitrationService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, query: str, locale: str = "zh-CN", policy: str = "corp_standard_2026"):
        snap = self.lexicon.active_snapshot()
        seg = self.segmenter.segment_text(query, locale=locale, policy_profile=policy)
        rect = self.rectifier.rectify(seg, snapshot=snap)
        dec = self.disambiguator.disambiguate(seg, rect, snapshot=snap)
        itin = self.slots.parse_slots(seg, rect, dec, policy_profile=policy)
        ruling = self.arbitrator.arbitrate(seg, dec, itin, snap)
        return seg, dec, itin, ruling

    def test_same_city_flight_and_hotel_is_consistent(self) -> None:
        """Flight landing and hotel anchor in one city produce a bookable CONSISTENT verdict."""
        _, _, itin, ruling = self._run("从上海虹桥飞大阪关西 2026-07-10 住新大阪四星酒店 1300元")
        self.assertEqual(ruling.verdict, VERDICT_CONSISTENT)
        self.assertTrue(ruling.bookable)
        self.assertEqual(ruling.flight_city, "OSA")
        self.assertEqual(ruling.hotel_city, "OSA")
        self.assertEqual(ruling.hotel_directive.action, "AS_PACK")
        self.assertFalse(ruling.hotel_directive.split_order_allowed)
        codes = {e.code for e in ruling.evidence}
        self.assertIn(EVIDENCE_FLIGHT_DESTINATION, codes)
        self.assertIn(EVIDENCE_EXPLICIT_STAY_ANCHOR, codes)
        self.assertTrue(itin.valid)

    def test_ground_transfer_leg_makes_hotel_city_authoritative(self) -> None:
        """An explicit onward rail leg plus stay anchor keeps the hotel city in one package."""
        _, _, _, ruling = self._run(
            "PVG to KIX 2026-07-10 then shinkansen to shinjuku 4-star hotel", locale="en-US"
        )
        self.assertEqual(ruling.verdict, VERDICT_HOTEL_CITY_AUTHORITATIVE)
        self.assertEqual(ruling.flight_city, "OSA")
        self.assertEqual(ruling.hotel_city, "TYO")
        self.assertEqual(ruling.hotel_directive.action, "APPLY_HOTEL_CITY")
        self.assertEqual(ruling.hotel_directive.city_code, "TYO")
        self.assertFalse(ruling.hotel_directive.split_order_allowed)
        codes = {e.code for e in ruling.evidence}
        self.assertIn(EVIDENCE_GROUND_TRANSFER_LEG, codes)

    def test_chinese_ground_transfer_cue_survives_tokenizer_split(self) -> None:
        """Raw-text substring matching detects 新干线 even when the CJK tokenizer splits it."""
        _, _, _, ruling = self._run("飞大阪关西再坐新干线到东京 2026-07-10 住新宿四星酒店")
        self.assertEqual(ruling.verdict, VERDICT_HOTEL_CITY_AUTHORITATIVE)
        self.assertIn(
            EVIDENCE_GROUND_TRANSFER_LEG,
            {e.code for e in ruling.evidence},
        )

    def test_multi_night_stay_corroborates_hotel_city(self) -> None:
        """A confirmed multi-night stay in the non-flight city is independent stay evidence."""
        _, _, _, ruling = self._run("从上海虹桥飞大阪关西 2026-07-10 住东京新宿 住3晚 四星")
        self.assertEqual(ruling.verdict, VERDICT_HOTEL_CITY_AUTHORITATIVE)
        self.assertEqual(ruling.hotel_city, "TYO")
        self.assertIn(EVIDENCE_MULTI_NIGHT_STAY, {e.code for e in ruling.evidence})

    def test_named_hotel_booking_city_is_authoritative(self) -> None:
        """An explicit hotel-booking phrase naming the city is confirmable stay evidence."""
        _, _, _, ruling = self._run("从上海虹桥飞大阪关西 2026-07-10 想订上海的酒店")
        self.assertEqual(ruling.verdict, VERDICT_HOTEL_CITY_AUTHORITATIVE)
        self.assertEqual(ruling.hotel_directive.city_code, "SH")

    def test_destination_fallback_anchor_defers_to_flight_city(self) -> None:
        """When the hotel anchor merely mirrors the flight destination, the flight city wins."""
        _, _, _, ruling = self._run("飞大阪关西 2026-07-10 四星酒店 1300元")
        self.assertEqual(ruling.flight_city, "OSA")
        # Same city here, so no conflict; but the fallback nature must be recorded as evidence.
        self.assertIn(EVIDENCE_STAY_ANCHOR_FALLBACK, {e.code for e in ruling.evidence})
        self.assertEqual(ruling.verdict, VERDICT_CONSISTENT)

    def test_weak_evidence_cross_city_conflict_goes_pending(self) -> None:
        """A bare stay preposition without independent stay evidence cannot auto-order."""
        _, _, _, ruling = self._run("从上海虹桥飞大阪关西 2026-07-10 住上海的酒店")
        self.assertEqual(ruling.verdict, VERDICT_PENDING_CONFIRMATION)
        self.assertFalse(ruling.bookable)
        self.assertEqual(ruling.hotel_directive.action, "HOLD")
        self.assertIsNone(ruling.hotel_directive.city_code)
        self.assertFalse(ruling.hotel_directive.split_order_allowed)
        self.assertEqual(ruling.flight_city, "OSA")
        self.assertEqual(ruling.hotel_city, "SH")
        self.assertTrue(ruling.rationale)

    def test_multi_city_homonym_landmark_blocks_auto_ordering(self) -> None:
        """A cross-city homonym binding the stay anchor blocks ordering even if margin is wide."""
        _, dec, _, ruling = self._run("从上海虹桥飞东京羽田 2026-06-20 住中山公园四星")
        # The homonym genuinely carries two distinct city candidates upstream.
        homonym = next(res for res in dec.resolutions if res.mention_text == "中山公园")
        self.assertGreaterEqual(len({c.city_code for c in homonym.candidates}), 2)
        self.assertEqual(ruling.verdict, VERDICT_BLOCKED_AMBIGUOUS)
        self.assertFalse(ruling.bookable)
        self.assertEqual(ruling.hotel_directive.action, "BLOCK")
        self.assertIn("中山公园", ruling.ambiguous_mentions)
        self.assertIn(EVIDENCE_MULTI_CITY_AMBIGUITY, {e.code for e in ruling.evidence})

    def test_incidental_homonym_not_blocking_unbound_mention(self) -> None:
        """A multi-city homonym that does not bind an endpoint must not block a clean itinerary."""
        # 朝阳 appears as both Beijing CBD and Liaoning city but only the airport route binds.
        _, _, _, ruling = self._run("从北京首都飞东京羽田 2026-07-10 住新宿四星酒店")
        self.assertEqual(ruling.verdict, VERDICT_CONSISTENT)
        self.assertNotIn(EVIDENCE_MULTI_CITY_AMBIGUITY, {e.code for e in ruling.evidence})

    def test_ood_query_emits_blocking_verdict_without_hold_verdict(self) -> None:
        """OOD-gated non-travel text is blocked and carries the OOD evidence basis."""
        _, _, _, ruling = self._run("如何排查Python内存泄漏以及SQLite WAL日志锁表问题")
        self.assertEqual(ruling.verdict, VERDICT_OOD_BLOCKED)
        self.assertFalse(ruling.bookable)
        self.assertEqual(ruling.hotel_directive.action, "BLOCK")
        self.assertIn(EVIDENCE_OOD_REJECTION, {e.code for e in ruling.evidence})

    def test_ruling_is_stamped_with_active_lexicon_identity(self) -> None:
        """Every arbitration record carries the batch_id/checksum used by upstream modules."""
        snap = self.lexicon.active_snapshot()
        _, _, _, ruling = self._run("从上海虹桥飞大阪关西 2026-07-10 住新大阪四星酒店")
        self.assertEqual(ruling.batch_id, snap.batch_id)
        self.assertEqual(ruling.lexicon_checksum, snap.checksum)

    def test_verdict_dict_round_trip_contains_audit_fields(self) -> None:
        """The serialized ruling retains evidence, directive, and Chinese rationale."""
        _, _, _, ruling = self._run("从上海虹桥飞大阪关西 2026-07-10 住上海的酒店")
        payload = ruling.to_dict()
        self.assertEqual(payload["verdict"], VERDICT_PENDING_CONFIRMATION)
        self.assertTrue(payload["evidence"])
        self.assertIn("reason", payload["hotel_directive"])
        self.assertTrue(payload["rationale"])
        self.assertEqual(payload["flight_city"], "OSA")
        self.assertEqual(payload["hotel_city"], "SH")


if __name__ == "__main__":
    unittest.main()
