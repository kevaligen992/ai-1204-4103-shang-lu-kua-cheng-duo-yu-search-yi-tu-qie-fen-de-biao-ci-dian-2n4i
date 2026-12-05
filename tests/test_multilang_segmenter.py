"""Unit tests for multilingual mixed-script travel query segmentation (M1)."""

from __future__ import annotations

import unittest

from travel_intent_parser.core.geo_vault import QueryValidationError
from travel_intent_parser.multilang_segmenter.contracts import RawQueryEnvelope, ScriptCategory
from travel_intent_parser.multilang_segmenter.service import MultilangSegmenterService


class TestMultilangSegmenter(unittest.TestCase):
    def setUp(self) -> None:
        self.service = MultilangSegmenterService()

    def test_fullwidth_emoji_mixed_offsets_preserved_trap45(self) -> None:
        """TRAP-45: Exact original character offsets must hold across emoji, zero-width, and full-width chars."""
        raw = "✈️\u200b从ＳＨ　hongqio飞hanedaa　2026-06-20　五星酒店　1900元"
        result = self.service.segment_text(raw, locale="zh-CN")
        self.assertTrue(result.offset_verified)
        self.assertGreaterEqual(result.dropped_invisible_count, 1)

        for tok in result.tokens:
            self.assertEqual(
                raw[tok.span.start : tok.span.end],
                tok.surface,
                msg=f"Span mismatch for token {tok}",
            )

        fw_tokens = [tok for tok in result.tokens if tok.is_fullwidth_mapped]
        self.assertTrue(any(tok.surface == "ＳＨ" and tok.normalized == "sh" for tok in fw_tokens))
        self.assertTrue(any(tok.category == ScriptCategory.EMOJI and tok.surface == "✈️" for tok in result.tokens))

    def test_cn_en_jp_mixed_scripts_and_compounds(self) -> None:
        """Mixed Japanese Kana, Kanji, ISO date, and currency compounds are segmented cleanly."""
        raw = "北京首都から羽田空港まで 2026-06-25 ホテル 4星 1400元"
        result = self.service.segment_text(raw, locale="ja-JP")
        categories = {tok.category for tok in result.tokens}
        self.assertIn(ScriptCategory.CJK, categories)
        self.assertIn(ScriptCategory.KANA, categories)
        self.assertIn(ScriptCategory.DATE_EXPR, categories)
        self.assertIn(ScriptCategory.CURRENCY_EXPR, categories)
        self.assertIn(ScriptCategory.STAR_EXPR, categories)
        for tok in result.tokens:
            self.assertEqual(raw[tok.span.start : tok.span.end], tok.surface)

    def test_iata_and_flight_number_classification(self) -> None:
        """Uppercase 3-letter airport codes and airline flight numbers get distinct categories."""
        raw = "PVG to HND flight CA1832 2026-07-02 $210"
        result = self.service.segment_text(raw, locale="en-US")
        by_norm = {tok.normalized: tok for tok in result.tokens}
        self.assertEqual(by_norm["pvg"].category, ScriptCategory.IATA_CODE)
        self.assertEqual(by_norm["hnd"].category, ScriptCategory.IATA_CODE)
        self.assertEqual(by_norm["ca1832"].category, ScriptCategory.FLIGHT_NO)
        self.assertEqual(by_norm["$210"].category, ScriptCategory.CURRENCY_EXPR)

    def test_register_dynamic_cjk_terms_updates_segmentation(self) -> None:
        """Hot-loaded CJK aliases registered dynamically improve greedy boundary splits."""
        raw = "从虹桥枢纽去天府机场"
        count = self.service.register_cjk_terms(["虹桥枢纽", "天府机场"])
        self.assertGreaterEqual(count, 2)
        result = self.service.segment_text(raw)
        surfaces = [tok.surface for tok in result.tokens]
        self.assertIn("虹桥枢纽", surfaces)
        self.assertIn("天府机场", surfaces)

    def test_empty_and_oversized_queries_rejected(self) -> None:
        """Blank queries and queries beyond 1024 characters raise QueryValidationError."""
        with self.assertRaises(QueryValidationError):
            self.service.segment(RawQueryEnvelope(raw_text="   \t  "))
        with self.assertRaises(QueryValidationError):
            self.service.segment(RawQueryEnvelope(raw_text="上海" * 600))
        ratio = self.service.travel_cue_ratio(self.service.segment_text("从上海飞东京 2026-06-20 酒店 800元"))
        self.assertGreater(ratio, 0.5)


if __name__ == "__main__":
    unittest.main()
