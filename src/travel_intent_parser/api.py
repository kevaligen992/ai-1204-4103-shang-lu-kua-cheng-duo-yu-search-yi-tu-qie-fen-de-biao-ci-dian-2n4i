"""Pure-stdlib HTTP API gateway and TravelIntentGateway pipeline orchestrator."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from travel_intent_parser.core.geo_vault import (
    GatewayError,
    GeoVault,
    HoldConfirmationError,
    QueryValidationError,
    load_gateway_config,
)
from travel_intent_parser.cross_city_arbitration.contracts import HOLD_VERDICTS
from travel_intent_parser.cross_city_arbitration.service import CrossCityArbitrationService
from travel_intent_parser.geo_lexicon_hotload.contracts import LexiconBatchSpec, LexiconSnapshot
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService
from travel_intent_parser.intent_trace_store.service import IntentTraceStoreService
from travel_intent_parser.itinerary_slots.contracts import PolicyCapConfig
from travel_intent_parser.itinerary_slots.service import ItinerarySlotsService
from travel_intent_parser.landmark_disambiguator.contracts import CalibrationConfig
from travel_intent_parser.landmark_disambiguator.service import LandmarkDisambiguatorService
from travel_intent_parser.multilang_segmenter.contracts import RawQueryEnvelope
from travel_intent_parser.multilang_segmenter.service import MultilangSegmenterService
from travel_intent_parser.pending_hold_ledger.service import PendingHoldLedgerService
from travel_intent_parser.route_rewrite_pack.service import RouteRewritePackService
from travel_intent_parser.spell_rectifier.contracts import BeamGuardConfig
from travel_intent_parser.spell_rectifier.service import SpellRectifierService

REGISTERED_ROUTES: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Service liveness, WAL status, and active lexicon batch"},
    {"method": "GET", "path": "/routes", "summary": "List available gateway HTTP routes"},
    {"method": "POST", "path": "/api/parse", "summary": "Parse multilingual travel query into rewrite pack and slots"},
    {"method": "POST", "path": "/api/lexicon/hotload", "summary": "Hot-load a versioned geo-lexicon batch"},
    {"method": "POST", "path": "/api/lexicon/rollback", "summary": "Roll back active geo-lexicon to prior batch"},
    {"method": "GET", "path": "/api/traces", "summary": "Query SQLite WAL parse traces, lineage, and rollback audits"},
    {"method": "GET", "path": "/api/holds", "summary": "List pending-confirmation cross-city hold orders"},
    {"method": "POST", "path": "/api/holds/confirm", "summary": "Explicitly confirm or release a pending hold order"},
)


class TravelIntentGateway:
    """End-to-end orchestrator wiring all seven travel intent parser modules."""

    def __init__(
        self,
        db_path: Path | str,
        config_path: Path | str | None = None,
        auto_seed: bool = True,
    ) -> None:
        self.config = load_gateway_config(config_path)
        self.project_root = Path(self.config["_project_root"])
        self.vault = GeoVault(db_path=db_path)

        self.segmenter = MultilangSegmenterService()
        self.lexicon = GeoLexiconHotloadService(self.vault)
        self.rectifier = SpellRectifierService(
            lexicon_service=self.lexicon,
            config=BeamGuardConfig.from_dict(self.config.get("spell_rectifier")),
        )
        self.disambiguator = LandmarkDisambiguatorService(
            lexicon_service=self.lexicon,
            config=CalibrationConfig.from_dict(self.config.get("disambiguator")),
        )
        self.slots = ItinerarySlotsService(
            policy_config=PolicyCapConfig.from_dict(
                self.config.get("policy_caps"),
                reference_date=str(self.config.get("reference_date", "2026-06-15")),
            )
        )
        cache_cfg = self.config.get("rewrite_cache") or {}
        self.rewriter = RouteRewritePackService(
            lexicon_service=self.lexicon,
            max_cache_entries=int(cache_cfg.get("max_entries", 256)),
        )
        self.traces = IntentTraceStoreService(self.vault)
        self.arbitrator = CrossCityArbitrationService()
        self.holds = PendingHoldLedgerService(self.vault)

        # Keep greedy CJK segmenter synchronized with hot-loaded lexicon aliases
        self.lexicon.register_listener(self._sync_segmenter_terms)

        if auto_seed and not self.lexicon.list_batches():
            self._load_seed_batches()
        else:
            try:
                self._sync_segmenter_terms(self.lexicon.active_snapshot(), "hydrate")
            except GatewayError:
                pass

    def _sync_segmenter_terms(self, snapshot: LexiconSnapshot, event_type: str) -> None:
        _ = event_type
        self.segmenter.register_cjk_terms(snapshot.all_normalized_aliases())

    def _load_seed_batches(self) -> None:
        for rel_path in self.config.get("seed_batches", []):
            candidate = Path(rel_path)
            if not candidate.is_absolute():
                candidate = self.project_root / candidate
            if candidate.is_file():
                audit = self.lexicon.hotload_from_file(candidate, reason="seed_bootstrap")
                self.traces.record_lexicon_audit(
                    event_type="hotload",
                    previous_batch_id=audit.previous_batch_id,
                    active_batch_id=audit.batch_id,
                    active_checksum=audit.checksum,
                    invalidated_cache_entries=self.rewriter.last_invalidated_count,
                    operator_note="seed_bootstrap",
                )

    def parse_query(
        self,
        raw_text: str,
        locale: str | None = None,
        policy_profile: str | None = None,
        override_logits: dict[str, float] | None = None,
        temperature: float | None = None,
        use_cache: bool = True,
        query_id: str = "",
    ) -> dict[str, Any]:
        """Run full 7-module travel intent parsing pipeline and persist WAL trace."""
        eff_locale = locale or str(self.config.get("default_locale", "zh-CN"))
        eff_policy = policy_profile or str(
            (self.config.get("rewrite_cache") or {}).get("default_policy_profile", "corp_standard_2026")
        )
        snapshot = self.lexicon.active_snapshot()

        envelope = RawQueryEnvelope(
            raw_text=raw_text,
            locale=eff_locale,
            policy_profile=eff_policy,
            query_id=query_id,
        )
        segmentation = self.segmenter.segment(envelope)
        rectification = self.rectifier.rectify(segmentation, snapshot=snapshot)
        decision = self.disambiguator.disambiguate(
            segmentation=segmentation,
            rectification=rectification,
            snapshot=snapshot,
            override_logits=override_logits,
            temperature=temperature,
        )
        itinerary = self.slots.parse_slots(
            segmentation=segmentation,
            rectification=rectification,
            decision=decision,
            policy_profile=eff_policy,
        )
        allow_cache = use_cache and override_logits is None and temperature is None
        pack = self.rewriter.assemble(
            segmentation=segmentation,
            rectification=rectification,
            decision=decision,
            itinerary=itinerary,
            policy_profile=eff_policy,
            use_cache=allow_cache,
            snapshot=snapshot,
        )
        trace = self.traces.record_parse_trace(
            snapshot=snapshot,
            decision=decision,
            itinerary=itinerary,
            pack=pack,
        )
        arbitration = self.arbitrator.arbitrate(
            segmentation=segmentation,
            decision=decision,
            itinerary=itinerary,
            snapshot=snapshot,
        )
        hold_record = None
        hold_created = False
        if arbitration.verdict in HOLD_VERDICTS:
            # Idempotent: an identical retry under the same batch returns the
            # original hold and never inserts a second pending order.
            hold_record, hold_created = self.holds.register_from_arbitration(
                raw_query=raw_text,
                locale=eff_locale,
                policy_profile=eff_policy,
                arbitration=arbitration,
                trace_id=trace.trace_id,
            )
        return {
            "trace_id": trace.trace_id,
            "active_lexicon": snapshot.to_summary(),
            "segmentation": segmentation.to_dict(),
            "rectification": rectification.to_dict(),
            "disambiguation": decision.to_dict(),
            "itinerary": itinerary.to_dict(),
            "policy_compliance": self.slots.summarize_policy_compliance(itinerary),
            "rewrite_pack": pack.to_dict(),
            "cross_city_arbitration": arbitration.to_dict(),
            "booking_gate": self._build_booking_gate(arbitration, hold_record, hold_created),
            "lineage": trace.lineage.to_dict(),
            "cache_diagnostics": self.rewriter.cache_diagnostics().to_dict(),
        }

    @staticmethod
    def _build_booking_gate(arbitration: Any, hold_record: Any, hold_created: bool) -> dict[str, Any]:
        """Project the arbitration verdict into a single downstream booking decision."""
        gate = {
            "verdict": arbitration.verdict,
            "auto_bookable": arbitration.bookable
            and arbitration.verdict not in HOLD_VERDICTS,
            "hotel_directive": arbitration.hotel_directive.to_dict(),
            "rationale": arbitration.rationale,
        }
        if hold_record is not None:
            gate["hold"] = {
                "hold_id": hold_record.hold_id,
                "status": hold_record.status,
                "reason_code": hold_record.reason_code,
                "batch_id": hold_record.batch_id,
                "lexicon_checksum": hold_record.lexicon_checksum,
                "created_now": hold_created,
                "confirmation_required": True,
            }
        return gate

    def hotload_lexicon(self, batch_payload: dict[str, Any], reason: str = "api_hotload") -> dict[str, Any]:
        """Hot-load a geo-lexicon batch, invalidate rewrite cache, and record audit event."""
        spec = LexiconBatchSpec.from_dict(batch_payload)
        audit = self.lexicon.hotload_batch(spec, reason=reason)
        invalidated = self.rewriter.last_invalidated_count
        audit_entry = self.traces.record_lexicon_audit(
            event_type="hotload",
            previous_batch_id=audit.previous_batch_id,
            active_batch_id=audit.batch_id,
            active_checksum=audit.checksum,
            invalidated_cache_entries=invalidated,
            operator_note=reason,
        )
        return {
            "activation": audit.to_dict(),
            "invalidated_cache_entries": invalidated,
            "audit_event": audit_entry.to_dict(),
            "cache_diagnostics": self.rewriter.cache_diagnostics().to_dict(),
        }

    def rollback_lexicon(self, target_batch_id: str | None = None, reason: str = "api_rollback") -> dict[str, Any]:
        """Roll back active geo-lexicon batch, purge rewrite cache, and log audit entry."""
        outcome = self.lexicon.rollback(target_batch_id=target_batch_id, reason=reason)
        invalidated = self.rewriter.last_invalidated_count
        audit_entry = self.traces.record_lexicon_audit(
            event_type="rollback",
            previous_batch_id=outcome.from_batch_id,
            active_batch_id=outcome.restored_batch_id,
            active_checksum=outcome.restored_checksum,
            invalidated_cache_entries=invalidated,
            operator_note=reason,
        )
        return {
            "rollback": outcome.to_dict(),
            "invalidated_cache_entries": invalidated,
            "audit_event": audit_entry.to_dict(),
            "cache_diagnostics": self.rewriter.cache_diagnostics().to_dict(),
        }

    def get_traces(
        self,
        batch_id: str | None = None,
        ood_only: bool = False,
        limit: int = 30,
    ) -> dict[str, Any]:
        """Query persisted parse traces, audits, and per-batch impact metrics."""
        records = self.traces.list_traces(batch_id=batch_id, ood_only=ood_only, limit=limit)
        return {
            "journal_mode": self.vault.journal_mode(),
            "active_lexicon": self.lexicon.active_snapshot().to_summary(),
            "batch_impacts": [item.to_dict() for item in self.traces.batch_impacts()],
            "audits": [item.to_dict() for item in self.traces.list_audits(limit=limit)],
            "traces": [rec.to_dict() for rec in records],
        }

    def list_holds(self, status: str | None = None, batch_id: str | None = None, limit: int = 30) -> dict[str, Any]:
        """List pending-confirmation hold orders with optional status/batch filters."""
        snapshot = self.lexicon.active_snapshot()
        records = self.holds.list_holds(status=status, batch_id=batch_id, limit=limit)
        return {
            "active_batch_id": snapshot.batch_id,
            "active_checksum": snapshot.checksum,
            "open_hold_count": self.holds.open_count(),
            "holds": [rec.to_dict() for rec in records],
        }

    def confirm_hold(self, hold_id: str, action: str = "confirm", reason: str = "operator_confirm") -> dict[str, Any]:
        """Explicitly confirm or release an OPEN hold; hotload/rollback never call this."""
        snapshot = self.lexicon.active_snapshot()
        note = reason or f"operator_{action}"
        if action == "confirm":
            record = self.holds.confirm(
                hold_id,
                confirmation_batch_id=snapshot.batch_id,
                operator_note=note,
            )
        elif action in ("release", "cancel"):
            record = self.holds.release(
                hold_id,
                confirmation_batch_id=snapshot.batch_id,
                operator_note=note,
            )
        else:
            raise QueryValidationError(
                f"Unsupported hold action '{action}'; expected confirm, release, or cancel"
            )
        return {
            "hold": record.to_dict(),
            "active_batch_id": snapshot.batch_id,
            "active_checksum": snapshot.checksum,
        }

    def health_report(self) -> dict[str, Any]:
        """Return health check payload for container readiness and diagnostics."""
        snap = self.lexicon.active_snapshot()
        return {
            "status": "ok",
            "service": self.config.get("service_name", "travel_intent_parser"),
            "journal_mode": self.vault.journal_mode(),
            "active_batch_id": snap.batch_id,
            "active_checksum": snap.checksum,
            "entry_count": len(snap.entries),
            "alias_count": len(snap.alias_index),
            "cache": self.rewriter.cache_diagnostics().to_dict(),
            "pending_holds": self.holds.health_summary(),
        }


def handle_http(
    method: str,
    path: str,
    body: dict[str, Any] | None,
    query_params: dict[str, list[str]] | None,
    gateway: TravelIntentGateway,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP request dispatcher testable without opening sockets."""
    verb = method.upper()
    clean_path = path.rstrip("/") or "/"
    params = query_params or {}
    payload = body if isinstance(body, dict) else {}

    try:
        if verb == "GET" and clean_path == "/healthz":
            return 200, gateway.health_report()
        if verb == "GET" and clean_path == "/routes":
            return 200, {"service": "travel_intent_parser", "routes": list(REGISTERED_ROUTES)}
        if verb == "POST" and clean_path == "/api/parse":
            raw_text = payload.get("query")
            if not isinstance(raw_text, str) or not raw_text.strip():
                raise QueryValidationError("Field 'query' must be a non-empty string")
            override_logits = payload.get("override_logits")
            if override_logits is not None and not isinstance(override_logits, dict):
                raise QueryValidationError("Field 'override_logits' must be a JSON object")
            temp = payload.get("temperature")
            result = gateway.parse_query(
                raw_text=raw_text,
                locale=payload.get("locale"),
                policy_profile=payload.get("policy_profile"),
                override_logits=override_logits,
                temperature=float(temp) if temp is not None else None,
                use_cache=bool(payload.get("use_cache", True)),
                query_id=str(payload.get("query_id", "")),
            )
            return 200, result
        if verb == "POST" and clean_path == "/api/lexicon/hotload":
            batch_data = payload.get("batch", payload)
            if not isinstance(batch_data, dict) or "batch_id" not in batch_data:
                raise QueryValidationError("Hotload payload must include 'batch_id' and 'entries'")
            reason = str(payload.get("reason", "api_hotload"))
            return 200, gateway.hotload_lexicon(batch_data, reason=reason)
        if verb == "POST" and clean_path == "/api/lexicon/rollback":
            target = payload.get("target_batch_id")
            reason = str(payload.get("reason", "api_rollback"))
            return 200, gateway.rollback_lexicon(
                target_batch_id=str(target) if target else None,
                reason=reason,
            )
        if verb == "GET" and clean_path == "/api/traces":
            batch_id = params.get("batch_id", [None])[0]
            ood_flag = str(params.get("ood_only", ["false"])[0]).lower() in ("1", "true", "yes")
            limit_raw = params.get("limit", ["30"])[0]
            limit = int(limit_raw) if str(limit_raw).isdigit() else 30
            return 200, gateway.get_traces(batch_id=batch_id, ood_only=ood_flag, limit=limit)
        if verb == "GET" and clean_path == "/api/holds":
            status = params.get("status", [None])[0]
            hold_batch = params.get("batch_id", [None])[0]
            limit_raw = params.get("limit", ["30"])[0]
            limit = int(limit_raw) if str(limit_raw).isdigit() else 30
            return 200, gateway.list_holds(status=status, batch_id=hold_batch, limit=limit)
        if verb == "POST" and clean_path == "/api/holds/confirm":
            hold_id = payload.get("hold_id")
            if not isinstance(hold_id, str) or not hold_id.strip():
                raise QueryValidationError("Field 'hold_id' must be a non-empty string")
            action = str(payload.get("action", "confirm"))
            reason = str(payload.get("reason", "operator_confirm"))
            return 200, gateway.confirm_hold(hold_id=hold_id.strip(), action=action, reason=reason)
        return 404, {"error_code": "NOT_FOUND", "message": f"Unknown route {verb} {clean_path}"}
    except HoldConfirmationError as exc:
        return exc.status_code, exc.to_payload()
    except GatewayError as exc:
        return exc.status_code, exc.to_payload()
    except (ValueError, KeyError, TypeError) as exc:
        return 400, {"error_code": "BAD_REQUEST", "message": str(exc)}


def make_http_handler(gateway: TravelIntentGateway) -> type[BaseHTTPRequestHandler]:
    """Create a BaseHTTPRequestHandler subclass bound to a TravelIntentGateway instance."""

    class GatewayRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, data: dict[str, Any]) -> None:
            encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _dispatch(self, method: str) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            query_params = urllib.parse.parse_qs(parsed.query)
            body_dict: dict[str, Any] | None = None
            content_len = int(self.headers.get("Content-Length", "0") or "0")
            if content_len > 0:
                raw_bytes = self.rfile.read(content_len)
                try:
                    body_dict = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    self._send_json(400, {"error_code": "INVALID_JSON", "message": str(exc)})
                    return
            status_code, response_body = handle_http(
                method=method,
                path=parsed.path,
                body=body_dict,
                query_params=query_params,
                gateway=gateway,
            )
            self._send_json(status_code, response_body)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

    return GatewayRequestHandler


def run_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    config_path: str | None = None,
    db_path: str | None = None,
) -> None:
    """Start the ThreadingHTTPServer serving the corporate travel intent gateway."""
    resolved_db = db_path or os.environ.get(
        "TRAVEL_GATEWAY_DB",
        str(Path(tempfile.gettempdir()) / "travel_intent_gateway.sqlite3"),
    )
    gateway = TravelIntentGateway(db_path=resolved_db, config_path=config_path, auto_seed=True)
    server = ThreadingHTTPServer((host, port), make_http_handler(gateway))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Travel Intent Parser HTTP API Gateway")
    parser.add_argument("--host", default=os.environ.get("TRAVEL_GATEWAY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("TRAVEL_GATEWAY_HTTP_PORT", "8000")))
    parser.add_argument("--config", default=None)
    parser.add_argument("--db", default=None)
    args = parser.parse_args(argv)
    run_server(host=args.host, port=args.port, config_path=args.config, db_path=args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
