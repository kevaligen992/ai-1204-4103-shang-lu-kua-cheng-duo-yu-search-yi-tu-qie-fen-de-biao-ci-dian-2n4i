"""Unit tests for SQLite WAL parse trace store, batch lineage, and rollback audit (M7)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travel_intent_parser.core.geo_vault import GeoVault
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService
from travel_intent_parser.intent_trace_store.service import IntentTraceStoreService
from travel_intent_parser.itinerary_slots.service import ItinerarySlotsService
from travel_intent_parser.landmark_disambiguator.service import LandmarkDisambiguatorService
from travel_intent_parser.multilang_segmenter.service import MultilangSegmenterService
from travel_intent_parser.route_rewrite_pack.service import RouteRewritePackService
from travel_intent_parser.spell_rectifier.service import SpellRectifierService

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestIntentTraceStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_trace_")
        self.db_path = Path(self._tmp.name) / "trace.sqlite3"
        self.vault = GeoVault(self.db_path)
        self.lexicon = GeoLexiconHotloadService(self.vault)
        self.lexicon.hotload_from_file(PROJECT_ROOT / "sample_data" / "geo_lexicon_v1.json")
        self.segmenter = MultilangSegmenterService()
        self.rectifier = SpellRectifierService(self.lexicon)
        self.disambiguator = LandmarkDisambiguatorService(self.lexicon)
        self.slots = ItinerarySlotsService()
        self.rewriter = RouteRewritePackService(self.lexicon)
        self.store = IntentTraceStoreService(self.vault)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _record_query(self, query: str):
        snap = self.lexicon.active_snapshot()
        seg = self.segmenter.segment_text(query)
        rect = self.rectifier.rectify(seg, snapshot=snap)
        dec = self.disambiguator.disambiguate(seg, rect, snapshot=snap)
        itin = self.slots.parse_slots(seg, rect, dec)
        pack = self.rewriter.assemble(seg, rect, dec, itin, snapshot=snap)
        return self.store.record_parse_trace(snap, dec, itin, pack)

    def test_parse_trace_persists_verified_cross_module_lineage(self) -> None:
        """Persisted trace records aligned batch_id and checksum across four participating modules."""
        rec = self._record_query("从上海虹桥飞东京羽田 2026-06-20 住新宿四星酒店 1200元以内")
        self.assertTrue(rec.lineage.lineage_consistent)
        self.assertEqual(len(rec.lineage.modules_participating), 4)
        self.assertEqual(rec.lineage.lexicon_batch_id, rec.lineage.disambiguator_batch_id)
        self.assertEqual(rec.lineage.lexicon_checksum, rec.lineage.rewrite_pack_checksum)

        fetched = self.store.list_traces(batch_id="geo_batch_2026q2_v1")
        self.assertEqual(len(fetched), 1)
        self.assertEqual(fetched[0].trace_id, rec.trace_id)

    def test_ood_filter_returns_only_rejected_traces(self) -> None:
        """Querying with ood_only=True returns strictly OOD-rejected parse traces."""
        self._record_query("从上海浦东飞北京首都 2026-06-20")
        self._record_query("如何优化Python字典内存占用和垃圾回收")
        all_traces = self.store.list_traces()
        ood_traces = self.store.list_traces(ood_only=True)
        self.assertEqual(len(all_traces), 2)
        self.assertEqual(len(ood_traces), 1)
        self.assertTrue(ood_traces[0].ood_rejected)

    def test_rollback_audit_records_cache_invalidation_counts(self) -> None:
        """Hotload and rollback audit records persist cache invalidation counts in WAL."""
        self._record_query("从上海浦东飞北京首都 2026-06-20")
        v2_audit = self.lexicon.hotload_from_file(PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json")
        self.store.record_lexicon_audit(
            event_type="hotload",
            previous_batch_id=v2_audit.previous_batch_id,
            active_batch_id=v2_audit.batch_id,
            active_checksum=v2_audit.checksum,
            invalidated_cache_entries=self.rewriter.last_invalidated_count,
            operator_note="upgrade_v2",
        )
        rb = self.lexicon.rollback(reason="revert_v1")
        self.store.record_lexicon_audit(
            event_type="rollback",
            previous_batch_id=rb.from_batch_id,
            active_batch_id=rb.restored_batch_id,
            active_checksum=rb.restored_checksum,
            invalidated_cache_entries=self.rewriter.last_invalidated_count,
            operator_note="revert_v1",
        )
        audits = self.store.list_audits()
        self.assertEqual(len(audits), 2)
        self.assertEqual(audits[0].event_type, "rollback")
        self.assertEqual(audits[1].event_type, "hotload")
        self.assertGreaterEqual(audits[1].invalidated_cache_entries, 1)

    def test_batch_impact_summary_aggregates_across_v1_and_v2(self) -> None:
        """Per-batch impact summaries track trace counts, cache hits, and lineage consistency."""
        self._record_query("从上海浦东飞北京首都 2026-06-20")
        self._record_query("从上海浦东飞北京首都 2026-06-20")
        self.lexicon.hotload_from_file(PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json")
        self._record_query("飞大阪关西 2026-07-10")

        impacts = {item.batch_id: item for item in self.store.batch_impacts()}
        self.assertEqual(impacts["geo_batch_2026q2_v1"].total_traces, 2)
        self.assertEqual(impacts["geo_batch_2026q2_v1"].cache_hit_count, 1)
        self.assertEqual(impacts["geo_batch_2026q3_v2"].total_traces, 1)
        self.assertEqual(impacts["geo_batch_2026q3_v2"].consistent_lineage_count, 1)

    def test_diagnostics_snapshot_survives_new_store_connection(self) -> None:
        """Persisted traces and WAL journal mode are readable from an independent connection."""
        self._record_query("上海中山公园附近商务酒店 2026-06-22 住3晚 预算800元")
        fresh_store = IntentTraceStoreService(GeoVault(self.db_path))
        diag = fresh_store.build_diagnostics_snapshot(limit=10)
        self.assertEqual(diag["journal_mode"], "wal")
        self.assertEqual(diag["trace_count"], 1)


if __name__ == "__main__":
    unittest.main()
