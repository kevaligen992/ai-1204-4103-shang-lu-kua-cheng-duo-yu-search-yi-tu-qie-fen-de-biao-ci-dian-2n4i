"""End-to-end integration tests for HTTP API dispatcher, CLI subcommands, and WAL lifecycle."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from travel_intent_parser.api import TravelIntentGateway, handle_http
from travel_intent_parser.cli import main as cli_main

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestE2EGateway(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_e2e_")
        self.db_path = Path(self._tmp.name) / "e2e_gateway.sqlite3"
        self.gateway = TravelIntentGateway(db_path=self.db_path, auto_seed=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_http_healthz_and_routes_discovery(self) -> None:
        """GET /healthz and /routes return WAL status, active lexicon batch, and route registry."""
        code_h, health = handle_http("GET", "/healthz", None, None, self.gateway)
        self.assertEqual(code_h, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["journal_mode"], "wal")
        self.assertEqual(health["active_batch_id"], "geo_batch_2026q2_v1")

        code_r, routes = handle_http("GET", "/routes", None, None, self.gateway)
        self.assertEqual(code_r, 200)
        paths = {item["path"] for item in routes["routes"]}
        self.assertTrue(
            {
                "/healthz",
                "/routes",
                "/api/parse",
                "/api/lexicon/hotload",
                "/api/lexicon/rollback",
                "/api/traces",
                "/api/holds",
                "/api/holds/confirm",
            }
            <= paths
        )

    def test_cross_city_arbitration_and_hold_lifecycle_end_to_end(self) -> None:
        """M8/M9: conflict verdict, idempotent hold, batch pinning, and explicit confirmation."""
        v2_payload = json.loads((PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json").read_text(encoding="utf-8"))
        code_hl, _ = handle_http("POST", "/api/lexicon/hotload", {"batch": v2_payload}, None, self.gateway)
        self.assertEqual(code_hl, 200)

        pending_query = "从上海虹桥飞大阪关西 2026-07-10 住上海的酒店"
        code_p, first = handle_http("POST", "/api/parse", {"query": pending_query}, None, self.gateway)
        self.assertEqual(code_p, 200)
        self.assertEqual(first["cross_city_arbitration"]["verdict"], "PENDING_CONFIRMATION")
        self.assertFalse(first["booking_gate"]["auto_bookable"])
        hold_id = first["booking_gate"]["hold"]["hold_id"]
        self.assertTrue(first["booking_gate"]["hold"]["created_now"])

        # Same-query retry must not add a second pending order.
        code_r, retry = handle_http("POST", "/api/parse", {"query": pending_query}, None, self.gateway)
        self.assertEqual(code_r, 200)
        self.assertEqual(retry["booking_gate"]["hold"]["hold_id"], hold_id)
        self.assertFalse(retry["booking_gate"]["hold"]["created_now"])
        code_holds, holds = handle_http("GET", "/api/holds", None, {"status": ["OPEN"]}, self.gateway)
        self.assertEqual(code_holds, 200)
        self.assertEqual(holds["open_hold_count"], 1)

        # A blocked ambiguous landmark is also not auto-bookable.
        code_b, blocked = handle_http(
            "POST",
            "/api/parse",
            {"query": "从上海虹桥飞东京羽田 2026-06-20 住中山公园四星"},
            None,
            self.gateway,
        )
        self.assertEqual(code_b, 200)
        self.assertEqual(blocked["cross_city_arbitration"]["verdict"], "BLOCKED_AMBIGUOUS")
        self.assertEqual(blocked["booking_gate"]["hotel_directive"]["action"], "BLOCK")

        # Rollback switches the lexicon but the old OPEN hold is not auto-released.
        code_rb, _ = handle_http("POST", "/api/lexicon/rollback", {"reason": "e2e_rollback"}, None, self.gateway)
        self.assertEqual(code_rb, 200)
        _, still_open = handle_http("GET", "/api/holds", None, {"status": ["OPEN"]}, self.gateway)
        self.assertEqual(still_open["open_hold_count"], 2)
        pinned = next(item for item in still_open["holds"] if item["hold_id"] == hold_id)
        self.assertEqual(pinned["batch_id"], "geo_batch_2026q3_v2")
        self.assertIsNone(pinned["confirmed_at"])

        # Explicit confirmation resolves the hold and stamps the active batch.
        code_c, confirmed = handle_http(
            "POST",
            "/api/holds/confirm",
            {"hold_id": hold_id, "action": "confirm", "reason": "e2e_manual"},
            None,
            self.gateway,
        )
        self.assertEqual(code_c, 200)
        self.assertEqual(confirmed["hold"]["status"], "CONFIRMED")
        self.assertEqual(confirmed["active_batch_id"], "geo_batch_2026q2_v1")

    def test_failed_hotload_keeps_original_receipt(self) -> None:
        """A 409 hotload leaves active batch, cache, and pending holds untouched."""
        v2_payload = json.loads((PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json").read_text(encoding="utf-8"))
        handle_http("POST", "/api/lexicon/hotload", {"batch": v2_payload}, None, self.gateway)
        code_p, parsed = handle_http(
            "POST",
            "/api/parse",
            {"query": "从上海虹桥飞大阪关西 2026-07-10 住上海的酒店"},
            None,
            self.gateway,
        )
        self.assertEqual(code_p, 200)
        hold_id = parsed["booking_gate"]["hold"]["hold_id"]
        generation_before = parsed["cache_diagnostics"]["generation"]

        conflict = dict(v2_payload)
        conflict["batch_id"] = "geo_batch_overlap_e2e"
        conflict["effective_from"] = "2026-08-15T00:00:00Z"
        conflict["effective_to"] = "2026-09-15T00:00:00Z"
        code_409, err = handle_http("POST", "/api/lexicon/hotload", {"batch": conflict}, None, self.gateway)
        self.assertEqual(code_409, 409)
        self.assertEqual(err["error_code"], "LEXICON_INTERVAL_CONFLICT")

        health = self.gateway.health_report()
        self.assertEqual(health["active_batch_id"], "geo_batch_2026q3_v2")
        self.assertEqual(health["cache"]["generation"], generation_before)
        self.assertEqual(health["pending_holds"]["open_hold_count"], 1)
        hold = self.gateway.holds.get(hold_id)
        self.assertEqual(hold.status, "OPEN")

    def test_http_parse_hotload_rollback_and_traces_propagation(self) -> None:
        """Full HTTP lifecycle propagates lexicon changes through disambiguator, cache, and trace store."""
        q = "从上海虹桥飞大阪关西 2026-07-10 住新大阪四星酒店 1300元"
        code_1, res_1 = handle_http("POST", "/api/parse", {"query": q, "locale": "zh-CN"}, None, self.gateway)
        self.assertEqual(code_1, 200)
        self.assertEqual(res_1["active_lexicon"]["batch_id"], "geo_batch_2026q2_v1")
        # Before v2, Osaka Kansai is not in lexicon
        self.assertIsNone(res_1["itinerary"]["destination"])

        v2_payload = json.loads((PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json").read_text(encoding="utf-8"))
        code_hl, hl = handle_http("POST", "/api/lexicon/hotload", {"batch": v2_payload, "reason": "e2e_v2"}, None, self.gateway)
        self.assertEqual(code_hl, 200)
        self.assertEqual(hl["activation"]["batch_id"], "geo_batch_2026q3_v2")
        self.assertGreaterEqual(hl["invalidated_cache_entries"], 1)

        code_2, res_2 = handle_http("POST", "/api/parse", {"query": q, "locale": "zh-CN"}, None, self.gateway)
        self.assertEqual(code_2, 200)
        self.assertEqual(res_2["itinerary"]["destination"]["canonical_id"], "AIR_KIX")
        self.assertEqual(res_2["rewrite_pack"]["cache_stamp"]["cache_status"], "MISS")
        self.assertTrue(res_2["lineage"]["lineage_consistent"])

        code_rb, rb = handle_http("POST", "/api/lexicon/rollback", {"reason": "e2e_rollback"}, None, self.gateway)
        self.assertEqual(code_rb, 200)
        self.assertEqual(rb["rollback"]["restored_batch_id"], "geo_batch_2026q2_v1")

        code_tr, traces = handle_http("GET", "/api/traces", None, {"limit": ["10"]}, self.gateway)
        self.assertEqual(code_tr, 200)
        self.assertEqual(len(traces["traces"]), 2)
        self.assertGreaterEqual(len(traces["audits"]), 3)

    def test_http_rejects_overlapping_hotload_with_409_and_bad_parse_with_400(self) -> None:
        """Overlapping batch window returns HTTP 409; empty query returns HTTP 400."""
        code_bad, err_bad = handle_http("POST", "/api/parse", {"query": "   "}, None, self.gateway)
        self.assertEqual(code_bad, 400)
        self.assertEqual(err_bad["error_code"], "QUERY_VALIDATION_ERROR")

        v1_data = json.loads((PROJECT_ROOT / "sample_data" / "geo_lexicon_v1.json").read_text(encoding="utf-8"))
        conflict = dict(v1_data)
        conflict["batch_id"] = "geo_batch_overlap_409"
        conflict["effective_from"] = "2026-05-01T00:00:00Z"
        conflict["effective_to"] = "2026-06-15T00:00:00Z"
        code_409, err_409 = handle_http("POST", "/api/lexicon/hotload", {"batch": conflict}, None, self.gateway)
        self.assertEqual(code_409, 409)
        self.assertEqual(err_409["error_code"], "LEXICON_INTERVAL_CONFLICT")

    def test_cli_demo_and_degraded_emit_valid_json(self) -> None:
        """CLI demo and degraded commands exit 0 and print structured JSON summaries."""
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            rc_demo = cli_main(["demo"])
        self.assertEqual(rc_demo, 0)
        demo_data = json.loads(buf_demo.getvalue())
        self.assertEqual(demo_data["mode"], "demo")
        self.assertEqual(demo_data["v1_repeat_cache_status"], "HIT")
        self.assertEqual(demo_data["v2_osaka_destination"], "AIR_KIX")
        self.assertEqual(demo_data["post_hotload_cache_status"], "MISS")

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            rc_deg = cli_main(["degraded"])
        self.assertEqual(rc_deg, 0)
        deg_data = json.loads(buf_deg.getvalue())
        self.assertEqual(deg_data["mode"], "degraded")
        self.assertTrue(deg_data["interval_conflict_guard"]["overlap_blocked"])
        self.assertTrue(deg_data["order_independent_canonicalization"]["checksum_match"])

    def test_cli_parse_hotload_rollback_traces_against_shared_db(self) -> None:
        """CLI subcommands parse/hotload/rollback/traces share persistent WAL state."""
        db_str = str(Path(self._tmp.name) / "cli_shared.sqlite3")
        v2_file = str(PROJECT_ROOT / "sample_data" / "geo_lexicon_v2.json")

        for argv in (
            ["parse", "--db", db_str, "--query", "从上海虹桥飞东京羽田 2026-06-20"],
            ["hotload", "--db", db_str, "--batch-file", v2_file, "--reason", "cli_test"],
            ["parse", "--db", db_str, "--query", "飞成都天府 2026-07-15"],
            ["rollback", "--db", db_str, "--reason", "cli_revert"],
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_main(argv)
            self.assertEqual(rc, 0)
            json.loads(out.getvalue())

        traces_out = io.StringIO()
        with redirect_stdout(traces_out):
            rc_t = cli_main(["traces", "--db", db_str, "--limit", "10"])
        self.assertEqual(rc_t, 0)
        tr_payload = json.loads(traces_out.getvalue())
        self.assertEqual(tr_payload["active_lexicon"]["batch_id"], "geo_batch_2026q2_v1")
        self.assertEqual(len(tr_payload["traces"]), 2)


if __name__ == "__main__":
    unittest.main()
