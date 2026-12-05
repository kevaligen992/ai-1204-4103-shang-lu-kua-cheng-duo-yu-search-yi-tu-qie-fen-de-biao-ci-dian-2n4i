"""Unit tests for M9 pending-confirmation hold ledger and version-pin guarantees."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from travel_intent_parser.api import TravelIntentGateway, handle_http
from travel_intent_parser.core.geo_vault import HoldConfirmationError
from travel_intent_parser.cross_city_arbitration.contracts import (
    VERDICT_BLOCKED_AMBIGUOUS,
    VERDICT_PENDING_CONFIRMATION,
)
from travel_intent_parser.pending_hold_ledger.contracts import (
    HOLD_STATUS_CONFIRMED,
    HOLD_STATUS_OPEN,
    REASON_BLOCKED_AMBIGUOUS,
    REASON_PENDING_CONFIRMATION,
)
from travel_intent_parser.pending_hold_ledger.hold_ledger import build_idempotency_key

PROJECT_ROOT = Path(__file__).resolve().parents[1]

PENDING_QUERY = "从上海虹桥飞大阪关西 2026-07-10 住上海的酒店"
AMBIGUOUS_QUERY = "从上海虹桥飞东京羽田 2026-06-20 住中山公园四星"


class TestPendingHoldLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_holds_")
        self.db_path = Path(self._tmp.name) / "holds.sqlite3"
        self.gateway = TravelIntentGateway(db_path=self.db_path, auto_seed=True)
        self.v2_payload = json.loads(
            (PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json").read_text(encoding="utf-8")
        )
        self.gateway.hotload_lexicon(self.v2_payload, reason="test_seed_v2")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pending_conflict_persists_open_hold(self) -> None:
        """A weak-evidence cross-city conflict persists an OPEN, non-bookable hold."""
        res = self.gateway.parse_query(PENDING_QUERY, locale="zh-CN")
        self.assertEqual(res["cross_city_arbitration"]["verdict"], VERDICT_PENDING_CONFIRMATION)
        self.assertFalse(res["booking_gate"]["auto_bookable"])
        hold = res["booking_gate"]["hold"]
        self.assertTrue(hold["created_now"])
        self.assertEqual(hold["status"], HOLD_STATUS_OPEN)
        self.assertEqual(hold["reason_code"], REASON_PENDING_CONFIRMATION)
        self.assertEqual(hold["batch_id"], "geo_batch_2026q3_v2")
        self.assertEqual(self.gateway.holds.open_count(), 1)

    def test_ambiguous_landmark_persists_blocking_hold(self) -> None:
        """An unresolvable multi-city homonym persists a BLOCKED reason hold."""
        res = self.gateway.parse_query(AMBIGUOUS_QUERY, locale="zh-CN")
        self.assertEqual(res["cross_city_arbitration"]["verdict"], VERDICT_BLOCKED_AMBIGUOUS)
        hold = res["booking_gate"]["hold"]
        self.assertEqual(hold["reason_code"], REASON_BLOCKED_AMBIGUOUS)
        self.assertTrue(hold["confirmation_required"])

    def test_same_query_retry_does_not_create_duplicate_hold(self) -> None:
        """Re-parsing the identical query under the same batch returns the original hold."""
        first = self.gateway.parse_query(PENDING_QUERY, locale="zh-CN")
        first_hold = first["booking_gate"]["hold"]
        second = self.gateway.parse_query(PENDING_QUERY, locale="zh-CN")
        second_hold = second["booking_gate"]["hold"]
        self.assertEqual(first_hold["hold_id"], second_hold["hold_id"])
        self.assertFalse(second_hold["created_now"])
        self.assertEqual(self.gateway.holds.open_count(), 1)
        listed = self.gateway.list_holds()
        self.assertEqual(len(listed["holds"]), 1)

    def test_idempotency_key_is_query_and_version_bound(self) -> None:
        """The dedup key changes when the query or the lexicon version changes."""
        base = build_idempotency_key(PENDING_QUERY, "zh-CN", "corp_standard_2026", "b1", "csum1")
        same = build_idempotency_key(PENDING_QUERY, "zh-CN", "corp_standard_2026", "b1", "csum1")
        other_batch = build_idempotency_key(PENDING_QUERY, "zh-CN", "corp_standard_2026", "b2", "csum2")
        other_query = build_idempotency_key("飞大阪关西 住东京", "zh-CN", "corp_standard_2026", "b1", "csum1")
        self.assertEqual(base, same)
        self.assertNotEqual(base, other_batch)
        self.assertNotEqual(base, other_query)

    def test_hotload_never_auto_releases_old_batch_hold(self) -> None:
        """An OPEN hold created under v2 stays OPEN after rollback to v1 and a re-hotload."""
        created = self.gateway.parse_query(PENDING_QUERY, locale="zh-CN")
        hold_id = created["booking_gate"]["hold"]["hold_id"]
        created_batch = created["booking_gate"]["hold"]["batch_id"]

        self.gateway.rollback_lexicon(reason="rollback_during_pending")
        after_rollback = self.gateway.holds.get(hold_id)
        self.assertIsNotNone(after_rollback)
        self.assertEqual(after_rollback.status, HOLD_STATUS_OPEN)
        # The hold remains pinned to the batch that produced it, not the active one.
        self.assertEqual(after_rollback.batch_id, created_batch)
        self.assertEqual(self.gateway.lexicon.active_snapshot().batch_id, "geo_batch_2026q2_v1")

        # A later, non-overlapping v3 batch still must not release the version-pinned hold.
        v3_payload = dict(self.v2_payload)
        v3_payload["batch_id"] = "geo_batch_2026q4_v3"
        v3_payload["effective_from"] = "2026-10-01T00:00:00Z"
        v3_payload["effective_to"] = "2027-01-01T00:00:00Z"
        self.gateway.hotload_lexicon(v3_payload, reason="rehotload_v3")
        after_rehotload = self.gateway.holds.get(hold_id)
        self.assertEqual(after_rehotload.status, HOLD_STATUS_OPEN)
        self.assertIsNone(after_rehotload.confirmed_at)
        self.assertEqual(self.gateway.lexicon.active_snapshot().batch_id, "geo_batch_2026q4_v3")

    def test_explicit_confirmation_resolves_hold_and_stamps_active_batch(self) -> None:
        """Only an explicit confirm call transitions the hold to CONFIRMED with audit batch."""
        created = self.gateway.parse_query(PENDING_QUERY, locale="zh-CN")
        hold_id = created["booking_gate"]["hold"]["hold_id"]
        outcome = self.gateway.confirm_hold(hold_id, action="confirm", reason="manual_city_check")
        self.assertEqual(outcome["hold"]["status"], HOLD_STATUS_CONFIRMED)
        self.assertEqual(outcome["hold"]["operator_note"], "manual_city_check")
        self.assertEqual(outcome["hold"]["confirmation_batch_id"], "geo_batch_2026q3_v2")
        self.assertEqual(self.gateway.holds.open_count(), 0)

    def test_reconfirming_a_terminal_hold_is_rejected(self) -> None:
        """A confirmed hold cannot be confirmed a second time (409 HOLD_CONFIRMATION_ERROR)."""
        created = self.gateway.parse_query(PENDING_QUERY, locale="zh-CN")
        hold_id = created["booking_gate"]["hold"]["hold_id"]
        self.gateway.confirm_hold(hold_id, reason="first_confirm")
        with self.assertRaises(HoldConfirmationError) as ctx:
            self.gateway.confirm_hold(hold_id, reason="second_confirm")
        self.assertEqual(ctx.exception.error_code, "HOLD_CONFIRMATION_ERROR")
        self.assertEqual(ctx.exception.status_code, 409)

    def test_failed_hotload_preserves_original_receipt_and_hold(self) -> None:
        """A rejected overlapping hotload changes neither the active batch nor any OPEN hold."""
        created = self.gateway.parse_query(PENDING_QUERY, locale="zh-CN")
        hold_id = created["booking_gate"]["hold"]["hold_id"]
        conflict = dict(self.v2_payload)
        conflict["batch_id"] = "geo_batch_overlap_hold"
        conflict["effective_from"] = "2026-08-01T00:00:00Z"
        conflict["effective_to"] = "2026-09-01T00:00:00Z"
        code, body = handle_http(
            "POST", "/api/lexicon/hotload", {"batch": conflict}, None, self.gateway
        )
        self.assertEqual(code, 409)
        self.assertEqual(body["error_code"], "LEXICON_INTERVAL_CONFLICT")
        # Original receipt intact: active batch, cache generation, and hold all unchanged.
        self.assertEqual(self.gateway.lexicon.active_snapshot().batch_id, "geo_batch_2026q3_v2")
        hold = self.gateway.holds.get(hold_id)
        self.assertEqual(hold.status, HOLD_STATUS_OPEN)
        self.assertEqual(hold.batch_id, "geo_batch_2026q3_v2")

    def test_http_holds_routes_list_and_confirm(self) -> None:
        """GET /api/holds lists holds; POST /api/holds/confirm resolves one explicitly."""
        created = self.gateway.parse_query(PENDING_QUERY, locale="zh-CN")
        hold_id = created["booking_gate"]["hold"]["hold_id"]

        code_list, listed = handle_http("GET", "/api/holds", None, {"status": ["OPEN"]}, self.gateway)
        self.assertEqual(code_list, 200)
        self.assertEqual(listed["open_hold_count"], 1)
        self.assertEqual(listed["holds"][0]["hold_id"], hold_id)

        code_bad, bad = handle_http(
            "POST", "/api/holds/confirm", {"action": "confirm"}, None, self.gateway
        )
        self.assertEqual(code_bad, 400)
        self.assertEqual(bad["error_code"], "QUERY_VALIDATION_ERROR")

        code_ok, ok = handle_http(
            "POST",
            "/api/holds/confirm",
            {"hold_id": hold_id, "action": "confirm", "reason": "http_confirm"},
            None,
            self.gateway,
        )
        self.assertEqual(code_ok, 200)
        self.assertEqual(ok["hold"]["status"], HOLD_STATUS_CONFIRMED)

        code_missing, missing = handle_http(
            "POST",
            "/api/holds/confirm",
            {"hold_id": "hold_does_not_exist", "action": "confirm"},
            None,
            self.gateway,
        )
        self.assertEqual(code_missing, 409)
        self.assertEqual(missing["error_code"], "HOLD_CONFIRMATION_ERROR")

    def test_health_report_exposes_open_hold_count(self) -> None:
        """Healthz surfaces pending hold diagnostics for operational visibility."""
        self.gateway.parse_query(PENDING_QUERY, locale="zh-CN")
        report = self.gateway.health_report()
        self.assertEqual(report["pending_holds"]["open_hold_count"], 1)
        self.assertEqual(len(report["pending_holds"]["open_hold_ids"]), 1)


if __name__ == "__main__":
    unittest.main()
