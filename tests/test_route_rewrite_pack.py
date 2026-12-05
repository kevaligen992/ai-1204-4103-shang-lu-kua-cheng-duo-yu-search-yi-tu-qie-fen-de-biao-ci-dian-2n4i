"""Unit tests for multi-intent rewrite pack assembler and versioned cache (M6)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travel_intent_parser.core.geo_vault import GeoVault
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService
from travel_intent_parser.itinerary_slots.service import ItinerarySlotsService
from travel_intent_parser.landmark_disambiguator.service import LandmarkDisambiguatorService
from travel_intent_parser.multilang_segmenter.service import MultilangSegmenterService
from travel_intent_parser.route_rewrite_pack.service import RouteRewritePackService
from travel_intent_parser.spell_rectifier.service import SpellRectifierService

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestRouteRewritePack(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_pack_")
        vault = GeoVault(Path(self._tmp.name) / "pack.sqlite3")
        self.lexicon = GeoLexiconHotloadService(vault)
        self.lexicon.hotload_from_file(PROJECT_ROOT / "sample_data" / "geo_lexicon_v1.json")
        self.segmenter = MultilangSegmenterService()
        self.rectifier = SpellRectifierService(self.lexicon)
        self.disambiguator = LandmarkDisambiguatorService(self.lexicon)
        self.slots = ItinerarySlotsService()
        self.rewriter = RouteRewritePackService(self.lexicon, max_cache_entries=12)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _assemble_query(self, query: str, locale: str = "zh-CN", policy: str = "corp_standard_2026", use_cache: bool = True):
        snap = self.lexicon.active_snapshot()
        seg = self.segmenter.segment_text(query, locale=locale, policy_profile=policy)
        rect = self.rectifier.rectify(seg, snapshot=snap)
        dec = self.disambiguator.disambiguate(seg, rect, snapshot=snap)
        itin = self.slots.parse_slots(seg, rect, dec, policy_profile=policy)
        return self.rewriter.assemble(seg, rect, dec, itin, policy_profile=policy, use_cache=use_cache, snapshot=snap)

    def test_lexicon_hotload_and_rollback_invalidate_cache_trap54(self) -> None:
        """TRAP-54: Hotloading v2 and rolling back to v1 both purge cached rewrite packs and bump generation."""
        query = "从上海虹桥飞东京羽田 2026-06-20 住新宿四星酒店 1200元以内"
        pack_1 = self._assemble_query(query)
        self.assertEqual(pack_1.cache_stamp.cache_status, "MISS")
        self.assertEqual(pack_1.cache_stamp.batch_id, "geo_batch_2026q2_v1")

        pack_2 = self._assemble_query(query)
        self.assertEqual(pack_2.cache_stamp.cache_status, "HIT")
        self.assertEqual(self.rewriter.cache_diagnostics().hits, 1)

        # Hotload v2 -> triggers listener invalidation
        self.lexicon.hotload_from_file(PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json")
        diag_after_v2 = self.rewriter.cache_diagnostics()
        self.assertEqual(diag_after_v2.current_size, 0)
        self.assertGreaterEqual(diag_after_v2.invalidations, 1)
        self.assertEqual(diag_after_v2.active_batch_id, "geo_batch_2026q3_v2")

        pack_v2 = self._assemble_query(query)
        self.assertEqual(pack_v2.cache_stamp.cache_status, "MISS")
        self.assertEqual(pack_v2.cache_stamp.batch_id, "geo_batch_2026q3_v2")
        self.assertNotEqual(pack_v2.cache_stamp.cache_key, pack_1.cache_stamp.cache_key)

        # Roll back to v1 -> triggers invalidation again
        self.lexicon.rollback(reason="test_trap54_rollback")
        self.assertEqual(self.rewriter.cache_diagnostics().current_size, 0)
        pack_restored = self._assemble_query(query)
        self.assertEqual(pack_restored.cache_stamp.cache_status, "MISS")
        self.assertEqual(pack_restored.cache_stamp.batch_id, "geo_batch_2026q2_v1")

    def test_multi_intent_clauses_cover_flight_hotel_and_policy(self) -> None:
        """Combined air + lodging query emits flight_search, hotel_search, and policy_guard clauses."""
        pack = self._assemble_query("从上海虹桥飞东京羽田 2026-06-20 住新宿四星酒店 1200元以内")
        verticals = [clause.vertical for clause in pack.clauses]
        self.assertEqual(verticals, ["flight_search", "hotel_search", "policy_guard"])
        self.assertFalse(pack.ood_rejected)

    def test_ood_query_emits_single_ood_fallback_clause(self) -> None:
        """Non-travel query emits only the ood_fallback clause with zero search terms."""
        pack = self._assemble_query("如何排查Python内存泄漏和SQLite锁表")
        self.assertTrue(pack.ood_rejected)
        self.assertEqual(len(pack.clauses), 1)
        self.assertEqual(pack.clauses[0].vertical, "ood_fallback")

    def test_policy_profile_isolates_cache_keys(self) -> None:
        """Different corporate policy profiles produce distinct cache entries and caps."""
        q = "from shanghai pudong to singapore changi 2026-06-28 5-star hotel 1600元"
        std_pack = self._assemble_query(q, locale="en-US", policy="corp_standard_2026")
        exec_pack = self._assemble_query(q, locale="en-US", policy="corp_exec_2026")
        self.assertNotEqual(std_pack.cache_stamp.cache_key, exec_pack.cache_stamp.cache_key)
        self.assertEqual(exec_pack.cache_stamp.cache_status, "MISS")

    def test_lru_eviction_respects_max_entries_and_bypass(self) -> None:
        """Inserting more distinct queries than max_entries triggers LRU eviction cleanly."""
        for idx in range(15):
            self._assemble_query(f"从上海浦东飞北京首都 2026-06-{(idx % 20) + 1:02d}")
        diag = self.rewriter.cache_diagnostics()
        self.assertLessEqual(diag.current_size, 12)
        self.assertGreaterEqual(diag.evictions, 3)

        bypassed = self._assemble_query("从上海浦东飞北京首都 2026-06-01", use_cache=False)
        self.assertEqual(bypassed.cache_stamp.cache_status, "BYPASS")


if __name__ == "__main__":
    unittest.main()
