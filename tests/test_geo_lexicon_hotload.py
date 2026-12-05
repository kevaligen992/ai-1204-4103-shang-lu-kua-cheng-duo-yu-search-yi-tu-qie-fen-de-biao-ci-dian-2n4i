"""Unit tests for SQLite WAL hot-reloadable geo-lexicon registry (M2)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from travel_intent_parser.core.geo_vault import (
    GeoVault,
    LexiconIntervalConflictError,
    LexiconRollbackError,
)
from travel_intent_parser.geo_lexicon_hotload.contracts import GeoAliasEntry, LexiconBatchSpec
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestGeoLexiconHotload(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_lex_")
        self.db_path = Path(self._tmp.name) / "lexicon.sqlite3"
        self.vault = GeoVault(self.db_path)
        self.service = GeoLexiconHotloadService(self.vault)
        self.v1_path = PROJECT_ROOT / "sample_data" / "geo_lexicon_v1.json"
        self.v2_path = PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_order_independent_alias_canonicalization_trap22(self) -> None:
        """TRAP-22: Permuting entries, duplicate canonical IDs, and alias case/order yields identical checksum."""
        entries_a = (
            GeoAliasEntry(
                canonical_id="LM_SH_ZHONGSHAN",
                canonical_name="上海长宁中山公园商圈",
                city_code="SH",
                city_name="上海",
                country_code="CN",
                entity_type="landmark",
                iata_code="",
                popularity_score=8.6,
                aliases=("中山公园", "ZhongShan  Park", "ＳＨ中山公园"),
            ),
            GeoAliasEntry(
                canonical_id="LM_BJ_ZHONGSHAN",
                canonical_name="北京东城中山公园",
                city_code="BJ",
                city_name="北京",
                country_code="CN",
                entity_type="landmark",
                iata_code="",
                popularity_score=8.1,
                aliases=("中山公园", "zhongshan park"),
            ),
            GeoAliasEntry(
                canonical_id="LM_SH_ZHONGSHAN",
                canonical_name="上海长宁中山公园商圈",
                city_code="sh",
                city_name="上海",
                country_code="cn",
                entity_type="landmark",
                iata_code="",
                popularity_score=8.4,
                aliases=("长宁中山公园", "zhongshan park"),
            ),
        )
        entries_b = tuple(reversed(entries_a))
        spec_a = LexiconBatchSpec(
            batch_id="perm_test_v1",
            release_channel="prod_corporate",
            effective_from="2026-04-01T00:00:00Z",
            effective_to="2026-07-01T00:00:00Z",
            description="order A",
            entries=entries_a,
        )
        spec_b = LexiconBatchSpec(
            batch_id="perm_test_v1",
            release_channel="prod_corporate",
            effective_from="2026-04-01T00:00:00Z",
            effective_to="2026-07-01T00:00:00Z",
            description="order B",
            entries=entries_b,
        )
        snap_a = GeoLexiconHotloadService.compile_snapshot(spec_a)
        snap_b = GeoLexiconHotloadService.compile_snapshot(spec_b)
        self.assertEqual(snap_a.checksum, snap_b.checksum)
        self.assertEqual(snap_a.alias_index, snap_b.alias_index)
        self.assertEqual(snap_a.alias_index["中山公园"], ("LM_SH_ZHONGSHAN", "LM_BJ_ZHONGSHAN"))

    def test_overlapping_batch_effective_window_rejected_trap25(self) -> None:
        """TRAP-25: Overlapping half-open effective intervals in same channel raise LexiconIntervalConflictError."""
        self.service.hotload_from_file(self.v1_path)
        raw_v1 = json.loads(self.v1_path.read_text(encoding="utf-8"))

        overlapping = dict(raw_v1)
        overlapping["batch_id"] = "geo_batch_2026q2_conflict"
        overlapping["effective_from"] = "2026-06-01T00:00:00Z"
        overlapping["effective_to"] = "2026-08-01T00:00:00Z"
        with self.assertRaises(LexiconIntervalConflictError) as ctx:
            self.service.hotload_batch(LexiconBatchSpec.from_dict(overlapping))
        self.assertEqual(ctx.exception.error_code, "LEXICON_INTERVAL_CONFLICT")
        self.assertEqual(ctx.exception.detail["conflicting_batch_id"], "geo_batch_2026q2_v1")

        # Inverted effective window [end, start) is also rejected
        inverted = dict(raw_v1)
        inverted["batch_id"] = "geo_batch_inverted"
        inverted["effective_from"] = "2026-09-01T00:00:00Z"
        inverted["effective_to"] = "2026-08-01T00:00:00Z"
        with self.assertRaises(LexiconIntervalConflictError):
            self.service.hotload_batch(LexiconBatchSpec.from_dict(inverted))

    def test_adjacent_half_open_hotload_succeeds_and_notifies_listeners(self) -> None:
        """Adjacent [Apr..Jul) and [Jul..Oct) batches hot-load cleanly and trigger listeners."""
        events: list[tuple[str, str]] = []
        self.service.register_listener(lambda snap, ev: events.append((ev, snap.batch_id)))

        audit_v1 = self.service.hotload_from_file(self.v1_path)
        audit_v2 = self.service.hotload_from_file(self.v2_path)
        self.assertEqual(audit_v1.batch_id, "geo_batch_2026q2_v1")
        self.assertEqual(audit_v2.batch_id, "geo_batch_2026q3_v2")
        self.assertEqual(audit_v2.previous_batch_id, "geo_batch_2026q2_v1")
        self.assertEqual(events, [("hotload", "geo_batch_2026q2_v1"), ("hotload", "geo_batch_2026q3_v2")])
        self.assertEqual(self.vault.journal_mode(), "wal")
        self.assertTrue(self.vault.manifest_path.is_file())

    def test_rollback_restores_previous_batch_and_updates_status(self) -> None:
        """Rolling back from v2 restores v1 snapshot and marks v2 rolled_back in SQLite WAL."""
        self.service.hotload_from_file(self.v1_path)
        self.service.hotload_from_file(self.v2_path)
        self.assertTrue(self.service.active_snapshot().lookup_alias("关西机场"))

        outcome = self.service.rollback(reason="verify_rollback")
        self.assertEqual(outcome.from_batch_id, "geo_batch_2026q3_v2")
        self.assertEqual(outcome.restored_batch_id, "geo_batch_2026q2_v1")
        self.assertEqual(self.service.active_snapshot().batch_id, "geo_batch_2026q2_v1")
        self.assertEqual(self.service.active_snapshot().lookup_alias("关西机场"), [])

        statuses = {row["batch_id"]: row["status"] for row in self.service.list_batches()}
        self.assertEqual(statuses["geo_batch_2026q2_v1"], "active")
        self.assertEqual(statuses["geo_batch_2026q3_v2"], "rolled_back")

    def test_rollback_without_prior_batch_raises_error(self) -> None:
        """Attempting rollback with only one batch or unknown target raises LexiconRollbackError."""
        self.service.hotload_from_file(self.v1_path)
        with self.assertRaises(LexiconRollbackError):
            self.service.rollback()
        with self.assertRaises(LexiconRollbackError):
            self.service.rollback(target_batch_id="nonexistent_batch")

    def test_wal_persistence_hydrates_on_new_service_instance(self) -> None:
        """A fresh GeoLexiconHotloadService instance hydrates active batch directly from SQLite WAL."""
        self.service.hotload_from_file(self.v1_path)
        reloaded = GeoLexiconHotloadService(GeoVault(self.db_path))
        self.assertEqual(reloaded.active_snapshot().batch_id, "geo_batch_2026q2_v1")
        self.assertGreater(len(reloaded.active_snapshot().entries), 10)


if __name__ == "__main__":
    unittest.main()
