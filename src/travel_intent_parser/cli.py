"""Argparse CLI for travel_intent_parser demo, degraded checks, hotload, rollback, and traces."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from travel_intent_parser.api import TravelIntentGateway
from travel_intent_parser.core.geo_vault import LexiconIntervalConflictError
from travel_intent_parser.geo_lexicon_hotload.contracts import LexiconBatchSpec
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if stripped:
            records.append(json.loads(stripped))
    return records


def _run_demo(config_path: str | None) -> dict[str, Any]:
    """Execute multilingual travel query demo plus hotload v2 and rollback lifecycle."""
    root = _project_root()
    with tempfile.TemporaryDirectory(prefix="travel_demo_") as tmp_dir:
        db_file = Path(tmp_dir) / "demo_gateway.sqlite3"
        gateway = TravelIntentGateway(db_path=db_file, config_path=config_path, auto_seed=True)

        normal_rows = _load_jsonl(root / "sample_data" / "travel_queries_normal.jsonl")
        parsed_v1: list[dict[str, Any]] = []
        for row in normal_rows:
            res = gateway.parse_query(
                raw_text=row["query"],
                locale=row.get("locale"),
                policy_profile=row.get("policy_profile"),
                query_id=row.get("query_id", ""),
            )
            parsed_v1.append(
                {
                    "query_id": row.get("query_id"),
                    "batch_id": res["active_lexicon"]["batch_id"],
                    "cache_status": res["rewrite_pack"]["cache_stamp"]["cache_status"],
                    "ood_rejected": res["disambiguation"]["ood_rejected"],
                    "top_confidence": res["disambiguation"]["top_confidence"],
                    "intent_modes": res["itinerary"]["intent_modes"],
                    "origin": res["itinerary"]["origin"]["canonical_id"] if res["itinerary"]["origin"] else None,
                    "destination": (
                        res["itinerary"]["destination"]["canonical_id"] if res["itinerary"]["destination"] else None
                    ),
                    "lineage_consistent": res["lineage"]["lineage_consistent"],
                }
            )

        # Verify cache HIT on repeated query before hotload
        repeat_res = gateway.parse_query(
            raw_text=normal_rows[0]["query"],
            locale=normal_rows[0].get("locale"),
            policy_profile=normal_rows[0].get("policy_profile"),
        )

        # Hot-load v2 lexicon batch (adds Osaka Kansai & Chengdu Tianfu)
        v2_payload = json.loads((root / "sample_data" / "geo_lexicon_v2.json").read_text(encoding="utf-8"))
        hotload_res = gateway.hotload_lexicon(v2_payload, reason="cli_demo_v2_upgrade")

        osaka_res = gateway.parse_query(
            raw_text="从上海虹桥飞大阪关西 2026-07-10 住新大阪四星酒店 1300元",
            locale="zh-CN",
        )
        post_hotload_repeat = gateway.parse_query(
            raw_text=normal_rows[0]["query"],
            locale=normal_rows[0].get("locale"),
            policy_profile=normal_rows[0].get("policy_profile"),
        )

        # Roll back to v1 and inspect traces
        rollback_res = gateway.rollback_lexicon(reason="cli_demo_rollback_verify")
        trace_report = gateway.get_traces(limit=20)

        return {
            "mode": "demo",
            "journal_mode": trace_report["journal_mode"],
            "v1_results": parsed_v1,
            "v1_repeat_cache_status": repeat_res["rewrite_pack"]["cache_stamp"]["cache_status"],
            "v2_hotload": {
                "batch_id": hotload_res["activation"]["batch_id"],
                "invalidated_cache_entries": hotload_res["invalidated_cache_entries"],
            },
            "v2_osaka_destination": (
                osaka_res["itinerary"]["destination"]["canonical_id"]
                if osaka_res["itinerary"]["destination"]
                else None
            ),
            "post_hotload_cache_status": post_hotload_repeat["rewrite_pack"]["cache_stamp"]["cache_status"],
            "rollback": rollback_res["rollback"],
            "batch_impacts": trace_report["batch_impacts"],
            "audit_count": len(trace_report["audits"]),
        }


def _run_degraded(config_path: str | None) -> dict[str, Any]:
    """Execute degraded/dirty travel inputs covering all seven trap safeguards."""
    root = _project_root()
    with tempfile.TemporaryDirectory(prefix="travel_degraded_") as tmp_dir:
        db_file = Path(tmp_dir) / "degraded_gateway.sqlite3"
        gateway = TravelIntentGateway(db_path=db_file, config_path=config_path, auto_seed=True)

        degraded_rows = _load_jsonl(root / "sample_data" / "travel_queries_degraded.jsonl")
        case_outcomes: list[dict[str, Any]] = []
        for row in degraded_rows:
            res = gateway.parse_query(
                raw_text=row["query"],
                locale=row.get("locale"),
                override_logits=row.get("override_logits"),
                query_id=row.get("query_id", ""),
            )
            case_outcomes.append(
                {
                    "query_id": row["query_id"],
                    "case": row["case"],
                    "offset_verified": res["segmentation"]["offset_verified"],
                    "corrected_count": res["rectification"]["corrected_count"],
                    "repetition_guard_triggers": res["rectification"]["repetition_guard_triggers"],
                    "ood_rejected": res["disambiguation"]["ood_rejected"],
                    "ood_reason": res["disambiguation"]["ood_reason"],
                    "top_confidence": res["disambiguation"]["top_confidence"],
                    "valid_itinerary": res["itinerary"]["valid"],
                    "issue_codes": [item["code"] for item in res["itinerary"]["validation_issues"]],
                }
            )

        # Verify TRAP-25: overlapping effective window rejected cleanly
        v1_data = json.loads((root / "sample_data" / "geo_lexicon_v1.json").read_text(encoding="utf-8"))
        overlap_payload = dict(v1_data)
        overlap_payload["batch_id"] = "geo_batch_2026q2_overlap"
        overlap_payload["effective_from"] = "2026-05-15T00:00:00Z"
        overlap_payload["effective_to"] = "2026-08-01T00:00:00Z"
        overlap_blocked = False
        overlap_error = ""
        try:
            gateway.hotload_lexicon(overlap_payload, reason="degraded_overlap_probe")
        except LexiconIntervalConflictError as exc:
            overlap_blocked = True
            overlap_error = exc.error_code

        # Verify TRAP-22: reversed entries and aliases produce identical deterministic checksum
        reversed_entries = list(reversed(v1_data["entries"]))
        for item in reversed_entries:
            item["aliases"] = list(reversed(item["aliases"]))
        snap_forward = GeoLexiconHotloadService.compile_snapshot(LexiconBatchSpec.from_dict(v1_data))
        rev_data = dict(v1_data)
        rev_data["entries"] = reversed_entries
        snap_reversed = GeoLexiconHotloadService.compile_snapshot(LexiconBatchSpec.from_dict(rev_data))

        return {
            "mode": "degraded",
            "cases": case_outcomes,
            "interval_conflict_guard": {
                "overlap_blocked": overlap_blocked,
                "error_code": overlap_error,
            },
            "order_independent_canonicalization": {
                "checksum_match": snap_forward.checksum == snap_reversed.checksum,
                "checksum": snap_forward.checksum,
            },
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="travel_intent_parser.cli",
        description="Corporate travel multilingual search intent parser & geo-lexicon gateway CLI",
    )
    parser.add_argument("--config", default=None, help="Optional path to travel_gateway.json")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal multilingual travel queries + hotload/rollback walkthrough")
    sub.add_parser("degraded", help="Run dirty/degraded inputs verifying numerical, OOD, beam, and interval guards")

    p_parse = sub.add_parser("parse", help="Parse a single travel search query")
    p_parse.add_argument("--query", required=True, help="Raw multilingual search query")
    p_parse.add_argument("--locale", default="zh-CN")
    p_parse.add_argument("--policy", default="corp_standard_2026")
    p_parse.add_argument("--db", required=True, help="Path to SQLite WAL database")

    p_hotload = sub.add_parser("hotload", help="Hot-load a geo-lexicon JSON batch file")
    p_hotload.add_argument("--batch-file", required=True, help="Path to lexicon batch JSON file")
    p_hotload.add_argument("--reason", default="cli_hotload")
    p_hotload.add_argument("--db", required=True, help="Path to SQLite WAL database")

    p_rollback = sub.add_parser("rollback", help="Roll back active geo-lexicon batch")
    p_rollback.add_argument("--target-batch", default=None, help="Optional explicit target batch_id")
    p_rollback.add_argument("--reason", default="cli_rollback")
    p_rollback.add_argument("--db", required=True, help="Path to SQLite WAL database")

    p_traces = sub.add_parser("traces", help="Inspect persisted parse traces and rollback audits")
    p_traces.add_argument("--batch-id", default=None)
    p_traces.add_argument("--ood-only", action="store_true")
    p_traces.add_argument("--limit", type=int, default=20)
    p_traces.add_argument("--db", required=True, help="Path to SQLite WAL database")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        output = _run_demo(args.config)
    elif args.command == "degraded":
        output = _run_degraded(args.config)
    elif args.command == "parse":
        gateway = TravelIntentGateway(db_path=args.db, config_path=args.config, auto_seed=True)
        output = gateway.parse_query(raw_text=args.query, locale=args.locale, policy_profile=args.policy)
    elif args.command == "hotload":
        gateway = TravelIntentGateway(db_path=args.db, config_path=args.config, auto_seed=True)
        payload = json.loads(Path(args.batch_file).read_text(encoding="utf-8"))
        output = gateway.hotload_lexicon(payload, reason=args.reason)
    elif args.command == "rollback":
        gateway = TravelIntentGateway(db_path=args.db, config_path=args.config, auto_seed=True)
        output = gateway.rollback_lexicon(target_batch_id=args.target_batch, reason=args.reason)
    elif args.command == "traces":
        gateway = TravelIntentGateway(db_path=args.db, config_path=args.config, auto_seed=True)
        output = gateway.get_traces(batch_id=args.batch_id, ood_only=args.ood_only, limit=args.limit)
    else:
        parser.error(f"Unsupported command: {args.command}")
        return 2

    sys.stdout.write(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
