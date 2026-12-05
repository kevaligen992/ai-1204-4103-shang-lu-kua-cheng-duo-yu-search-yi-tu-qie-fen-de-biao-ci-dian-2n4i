"""Unit tests for log-sum-exp stabilized landmark disambiguator & OOD gate (M4)."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from travel_intent_parser.core.geo_vault import GeoVault
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService
from travel_intent_parser.landmark_disambiguator.contracts import CalibrationConfig
from travel_intent_parser.landmark_disambiguator.service import LandmarkDisambiguatorService
from travel_intent_parser.multilang_segmenter.service import MultilangSegmenterService
from travel_intent_parser.spell_rectifier.service import SpellRectifierService

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestLandmarkDisambiguator(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_disamb_")
        vault = GeoVault(Path(self._tmp.name) / "disamb.sqlite3")
        self.lexicon = GeoLexiconHotloadService(vault)
        self.lexicon.hotload_from_file(PROJECT_ROOT / "sample_data" / "geo_lexicon_v1.json")
        self.segmenter = MultilangSegmenterService()
        self.rectifier = SpellRectifierService(self.lexicon)
        self.disambiguator = LandmarkDisambiguatorService(self.lexicon, CalibrationConfig())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_extreme_logits_logsumexp_stability_trap31(self) -> None:
        """TRAP-31: Extreme positive/negative raw logits (±1e4) produce finite calibrated probabilities summing to 1."""
        seg = self.segmenter.segment_text("去中山公园 2026-06-23 住酒店 650元")
        rect = self.rectifier.rectify(seg)
        decision = self.disambiguator.disambiguate(
            seg,
            rect,
            override_logits={
                "LM_SH_ZHONGSHAN": 10000.0,
                "LM_BJ_ZHONGSHAN": 9998.5,
                "LM_SZ_ZHONGSHAN": -10000.0,
            },
        )
        self.assertFalse(decision.ood_rejected)
        self.assertEqual(len(decision.resolutions), 1)
        res = decision.resolutions[0]
        self.assertEqual(res.selected.canonical_id, "LM_SH_ZHONGSHAN")
        prob_sum = sum(cand.calibrated_prob for cand in res.candidates)
        self.assertAlmostEqual(prob_sum, 1.0, places=5)
        for cand in res.candidates:
            self.assertTrue(math.isfinite(cand.calibrated_prob))
            self.assertGreaterEqual(cand.calibrated_prob, 0.0)
            self.assertLessEqual(cand.calibrated_prob, 1.0)
        self.assertTrue(math.isfinite(res.free_energy))

    def test_temperature_calibration_and_ood_rejection_trap44(self) -> None:
        """TRAP-44: Non-travel OOD queries are rejected and higher temperature softens top confidence."""
        ood_seg = self.segmenter.segment_text("如何排查Python内存泄漏以及SQLite WAL日志锁表问题")
        ood_rect = self.rectifier.rectify(ood_seg)
        ood_decision = self.disambiguator.disambiguate(ood_seg, ood_rect)
        self.assertTrue(ood_decision.ood_rejected)
        self.assertEqual(ood_decision.ood_reason, "NO_TRAVEL_LANDMARK_OR_SIGNAL")
        self.assertEqual(ood_decision.top_confidence, 0.0)

        # Temperature monotonicity: higher T softens probability without altering argmax
        amb_seg = self.segmenter.segment_text("去中山公园 2026-06-23 住酒店")
        amb_rect = self.rectifier.rectify(amb_seg)
        sharp = self.disambiguator.disambiguate(amb_seg, amb_rect, temperature=0.5)
        soft = self.disambiguator.disambiguate(amb_seg, amb_rect, temperature=3.0)
        self.assertEqual(
            sharp.resolutions[0].selected.canonical_id,
            soft.resolutions[0].selected.canonical_id,
        )
        self.assertGreater(sharp.top_confidence, soft.top_confidence)
        self.assertTrue(soft.ood_rejected)
        self.assertEqual(soft.ood_reason, "LOW_CALIBRATED_CONFIDENCE")

    def test_city_context_disambiguates_zhongshan_park(self) -> None:
        """Co-occurring Beijing context resolves ambiguous 中山公园 to Beijing rather than Shanghai."""
        seg = self.segmenter.segment_text("北京出差 中山公园 附近酒店 2026-06-24")
        rect = self.rectifier.rectify(seg)
        decision = self.disambiguator.disambiguate(seg, rect)
        self.assertFalse(decision.ood_rejected)
        park_res = next(r for r in decision.resolutions if "中山公园" in r.mention_text)
        self.assertEqual(park_res.selected.canonical_id, "LM_BJ_ZHONGSHAN")
        self.assertEqual(park_res.selected.city_code, "BJ")

    def test_country_context_disambiguates_san_jose_sjc_vs_sjo(self) -> None:
        """Silicon Valley context steers ambiguous 'san jose' to US SJC rather than Costa Rica SJO."""
        seg = self.segmenter.segment_text("from PVG to san jose silicon valley 2026-06-24")
        rect = self.rectifier.rectify(seg)
        decision = self.disambiguator.disambiguate(seg, rect)
        sj_res = next(r for r in decision.resolutions if r.mention_text == "san jose")
        self.assertEqual(sj_res.selected.canonical_id, "AIR_SJC")
        self.assertEqual(sj_res.selected.country_code, "US")

    def test_transport_cue_prefers_rail_station_for_hongqiao(self) -> None:
        """Rail cue boosts Shanghai Hongqiao Railway Station over airport."""
        seg = self.segmenter.segment_text("上海高铁 虹桥 2026-06-25")
        rect = self.rectifier.rectify(seg)
        decision = self.disambiguator.disambiguate(seg, rect)
        hq_res = next(r for r in decision.resolutions if r.mention_text == "虹桥")
        self.assertEqual(hq_res.selected.canonical_id, "RAIL_SHHQ")

    def test_live_hotload_propagates_to_disambiguator(self) -> None:
        """Hotloading v2 exposes newly added Osaka Kansai directly in disambiguation."""
        seg = self.segmenter.segment_text("飞大阪关西 2026-07-10")
        rect_v1 = self.rectifier.rectify(seg)
        dec_v1 = self.disambiguator.disambiguate(seg, rect_v1)
        self.assertTrue(dec_v1.ood_rejected)

        self.lexicon.hotload_from_file(PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json")
        rect_v2 = self.rectifier.rectify(seg)
        dec_v2 = self.disambiguator.disambiguate(seg, rect_v2)
        self.assertFalse(dec_v2.ood_rejected)
        self.assertEqual(dec_v2.batch_id, "geo_batch_2026q3_v2")
        self.assertEqual(dec_v2.resolutions[0].selected.canonical_id, "AIR_KIX")


if __name__ == "__main__":
    unittest.main()
