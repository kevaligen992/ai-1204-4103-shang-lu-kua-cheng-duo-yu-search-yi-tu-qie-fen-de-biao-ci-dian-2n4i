"""Unit tests for phonetic + edit-distance travel typo rectifier (M3)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travel_intent_parser.core.geo_vault import GeoVault
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService
from travel_intent_parser.multilang_segmenter.service import MultilangSegmenterService
from travel_intent_parser.spell_rectifier.contracts import BeamGuardConfig
from travel_intent_parser.spell_rectifier.service import SpellRectifierService

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestSpellRectifier(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_spell_")
        vault = GeoVault(Path(self._tmp.name) / "spell.sqlite3")
        self.lexicon = GeoLexiconHotloadService(vault)
        self.lexicon.hotload_from_file(PROJECT_ROOT / "sample_data" / "geo_lexicon_v1.json")
        self.segmenter = MultilangSegmenterService()
        self.rectifier = SpellRectifierService(self.lexicon, BeamGuardConfig())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pinyin_and_english_typo_rectification(self) -> None:
        """Pinyin and keyboard typos like hongqio / hanedaa rectify to canonical aliases."""
        seg = self.segmenter.segment_text("from hongqio to hanedaa 2026-06-20")
        report = self.rectifier.rectify(seg)
        self.assertGreaterEqual(report.corrected_count, 2)
        self.assertIn("hongqiao", report.rectified_tokens)
        self.assertIn("haneda", report.rectified_tokens)

    def test_cjk_homophone_typo_rectification(self) -> None:
        """Chinese homophone typos like 虹乔 and 东经 rectify to 虹桥 and 东京."""
        seg = self.segmenter.segment_text("从虹乔飞东经 2026-06-22")
        report = self.rectifier.rectify(seg)
        rect_map = {item.original_surface: item.rectified_text for item in report.corrections}
        self.assertEqual(rect_map.get("虹乔"), "虹桥")
        self.assertEqual(rect_map.get("东经"), "东京")

    def test_beam_length_and_repetition_guard_trap49(self) -> None:
        """TRAP-49: Repeated noisy tokens are suppressed by repetition guard and extreme length ratios are rejected."""
        seg = self.segmenter.segment_text("hongqiao hongqiao hongqiao hongqiao hongqiao to pudongg 2026-06-21")
        report = self.rectifier.rectify(seg)
        self.assertGreaterEqual(report.repetition_guard_triggers, 3)
        self.assertEqual(report.rectified_tokens.count("hongqiao"), 1)
        self.assertIn("pudong", report.rectified_tokens)

        # Verify length ratio guard blocks short 2-char gibberish from expanding to long landmark names
        seg_short = self.segmenter.segment_text("zx to pvgg")
        short_report = self.rectifier.rectify(seg_short)
        zx_item = next(item for item in short_report.corrections if item.original_normalized == "zx")
        self.assertEqual(zx_item.rectified_text, "zx")
        self.assertFalse(zx_item.was_corrected)

    def test_protected_dates_currencies_and_spans_preserved(self) -> None:
        """Dates, currency caps, and star ratings are never altered and keep exact raw spans."""
        raw = "✈️从ＳＨ　hongqio飞hanedaa　2026-06-20　五星酒店　1900元"
        seg = self.segmenter.segment_text(raw)
        report = self.rectifier.rectify(seg)
        for corr in report.corrections:
            self.assertEqual(raw[corr.span.start : corr.span.end], corr.original_surface)
        self.assertIn("2026-06-20", report.rectified_tokens)
        self.assertIn("1900元", report.rectified_tokens)

    def test_hotloaded_v2_aliases_used_immediately_in_rectifier(self) -> None:
        """After hotloading v2, typos for newly added Osaka Kansai rectify accurately."""
        self.lexicon.hotload_from_file(PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json")
        seg = self.segmenter.segment_text("fly to kansaii 2026-07-12")
        report = self.rectifier.rectify(seg)
        self.assertEqual(report.batch_id, "geo_batch_2026q3_v2")
        self.assertIn("kansai", report.rectified_tokens)


if __name__ == "__main__":
    unittest.main()
