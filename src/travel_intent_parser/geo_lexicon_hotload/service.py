"""Service facade for SQLite WAL geo-lexicon hot-loading and rollback."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from travel_intent_parser.core.geo_vault import (
    GeoVault,
    LexiconRollbackError,
    QueryValidationError,
    utc_now_iso,
)
from travel_intent_parser.geo_lexicon_hotload.contracts import (
    ActivationAudit,
    GeoAliasEntry,
    LexiconBatchSpec,
    LexiconSnapshot,
    RollbackOutcome,
)
from travel_intent_parser.geo_lexicon_hotload.interval_registry import (
    ScheduledInterval,
    build_lexicon_snapshot,
    validate_effective_interval,
)

SnapshotListener = Callable[[LexiconSnapshot, str], None]


class GeoLexiconHotloadService:
    """Manages versioned geo-lexicon batches in SQLite WAL with live snapshot propagation."""

    def __init__(self, vault: GeoVault) -> None:
        self._vault = vault
        self._active_snapshot: LexiconSnapshot | None = None
        self._listeners: list[SnapshotListener] = []
        self._hydrate_active_snapshot()

    def register_listener(self, listener: SnapshotListener) -> None:
        """Register downstream listener notified on hotload or rollback transitions."""
        if listener not in self._listeners:
            self._listeners.append(listener)

    def _notify_listeners(self, snapshot: LexiconSnapshot, event_type: str) -> None:
        for listener in self._listeners:
            listener(snapshot, event_type)

    def _hydrate_active_snapshot(self) -> None:
        with self._vault.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM geo_lexicon_batches WHERE status = 'active' ORDER BY loaded_at DESC LIMIT 1"
            ).fetchone()
            if row is None:
                self._active_snapshot = None
                return
            self._active_snapshot = self._load_snapshot_from_conn(conn, str(row["batch_id"]))

    def _load_snapshot_from_conn(self, conn: Any, batch_id: str) -> LexiconSnapshot:
        meta = conn.execute(
            "SELECT * FROM geo_lexicon_batches WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        if meta is None:
            raise LexiconRollbackError(f"Lexicon batch not found in SQLite store: {batch_id}")
        entry_rows = conn.execute(
            "SELECT * FROM geo_lexicon_entries WHERE batch_id = ? ORDER BY canonical_id ASC",
            (batch_id,),
        ).fetchall()
        entries = tuple(
            GeoAliasEntry(
                canonical_id=str(r["canonical_id"]),
                canonical_name=str(r["canonical_name"]),
                city_code=str(r["city_code"]),
                city_name=str(r["city_name"]),
                country_code=str(r["country_code"]),
                entity_type=str(r["entity_type"]),
                iata_code=str(r["iata_code"]),
                popularity_score=float(r["popularity_score"]),
                aliases=tuple(json.loads(str(r["aliases_json"]))),
            )
            for r in entry_rows
        )
        spec = LexiconBatchSpec(
            batch_id=str(meta["batch_id"]),
            release_channel=str(meta["release_channel"]),
            effective_from=str(meta["effective_from"]),
            effective_to=str(meta["effective_to"]),
            description=str(meta["description"]),
            entries=entries,
        )
        return build_lexicon_snapshot(spec)

    def active_snapshot(self) -> LexiconSnapshot:
        """Return currently active LexiconSnapshot, hydrating from WAL if needed."""
        if self._active_snapshot is None:
            self._hydrate_active_snapshot()
        if self._active_snapshot is None:
            raise QueryValidationError("No active geo-lexicon batch loaded in gateway")
        return self._active_snapshot

    @staticmethod
    def compile_snapshot(spec: LexiconBatchSpec) -> LexiconSnapshot:
        """Compile a deterministic canonical snapshot without mutating SQLite state."""
        return build_lexicon_snapshot(spec)

    def hotload_batch(self, spec: LexiconBatchSpec, reason: str = "hotload") -> ActivationAudit:
        """Validate interval/aliases, persist batch in SQLite WAL, and activate atomically."""
        snapshot = build_lexicon_snapshot(spec)
        now = utc_now_iso()
        previous_batch_id: str | None = None

        with self._vault.transaction() as conn:
            rows = conn.execute(
                "SELECT batch_id, release_channel, effective_from, effective_to, status FROM geo_lexicon_batches"
            ).fetchall()
            existing = [
                ScheduledInterval(
                    batch_id=str(r["batch_id"]),
                    release_channel=str(r["release_channel"]),
                    effective_from=str(r["effective_from"]),
                    effective_to=str(r["effective_to"]),
                    status=str(r["status"]),
                )
                for r in rows
            ]
            validate_effective_interval(spec, existing)

            active_row = conn.execute(
                "SELECT batch_id FROM geo_lexicon_batches WHERE status = 'active' LIMIT 1"
            ).fetchone()
            if active_row is not None:
                previous_batch_id = str(active_row["batch_id"])
                conn.execute(
                    "UPDATE geo_lexicon_batches SET status = 'superseded' WHERE batch_id = ?",
                    (previous_batch_id,),
                )

            conn.execute(
                """
                INSERT INTO geo_lexicon_batches (
                    batch_id, release_channel, effective_from, effective_to,
                    description, checksum, entry_count, alias_count, status, loaded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    snapshot.batch_id,
                    snapshot.release_channel,
                    snapshot.effective_from,
                    snapshot.effective_to,
                    spec.description,
                    snapshot.checksum,
                    len(snapshot.entries),
                    len(snapshot.alias_index),
                    now,
                ),
            )
            for entry in snapshot.entries:
                conn.execute(
                    """
                    INSERT INTO geo_lexicon_entries (
                        batch_id, canonical_id, canonical_name, city_code, city_name,
                        country_code, entity_type, iata_code, popularity_score, aliases_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        snapshot.batch_id,
                        entry.canonical_id,
                        entry.canonical_name,
                        entry.city_code,
                        entry.city_name,
                        entry.country_code,
                        entry.entity_type,
                        entry.iata_code,
                        entry.popularity_score,
                        json.dumps(list(entry.aliases), ensure_ascii=False),
                    ),
                )
            conn.execute(
                """
                INSERT INTO geo_lexicon_activations (
                    action, from_batch_id, to_batch_id, checksum, reason, acted_at
                ) VALUES ('hotload', ?, ?, ?, ?, ?)
                """,
                (previous_batch_id, snapshot.batch_id, snapshot.checksum, reason, now),
            )

        self._active_snapshot = snapshot
        self._vault.update_manifest(
            {
                "active_batch_id": snapshot.batch_id,
                "active_checksum": snapshot.checksum,
                "release_channel": snapshot.release_channel,
                "entry_count": len(snapshot.entries),
                "alias_count": len(snapshot.alias_index),
            }
        )
        self._notify_listeners(snapshot, "hotload")
        return ActivationAudit(
            batch_id=snapshot.batch_id,
            previous_batch_id=previous_batch_id,
            checksum=snapshot.checksum,
            entry_count=len(snapshot.entries),
            alias_count=len(snapshot.alias_index),
            acted_at=now,
            reason=reason,
        )

    def hotload_from_file(self, json_path: Path | str, reason: str = "file_hotload") -> ActivationAudit:
        """Load a LexiconBatchSpec JSON file from disk and hotload it."""
        path = Path(json_path)
        if not path.is_file():
            raise QueryValidationError(f"Lexicon batch file not found: {path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        return self.hotload_batch(LexiconBatchSpec.from_dict(payload), reason=reason)

    def rollback(self, target_batch_id: str | None = None, reason: str = "operator_rollback") -> RollbackOutcome:
        """Roll back the active lexicon to a target or immediately previous batch."""
        now = utc_now_iso()
        with self._vault.transaction() as conn:
            active_row = conn.execute(
                "SELECT batch_id FROM geo_lexicon_batches WHERE status = 'active' LIMIT 1"
            ).fetchone()
            if active_row is None:
                raise LexiconRollbackError("Cannot rollback when no active lexicon batch exists")
            current_batch_id = str(active_row["batch_id"])

            if target_batch_id:
                chosen = target_batch_id.strip()
            else:
                prev_row = conn.execute(
                    """
                    SELECT from_batch_id FROM geo_lexicon_activations
                    WHERE to_batch_id = ? AND from_batch_id IS NOT NULL
                    ORDER BY seq DESC LIMIT 1
                    """,
                    (current_batch_id,),
                ).fetchone()
                if prev_row is None or not prev_row["from_batch_id"]:
                    raise LexiconRollbackError(
                        f"No previous batch recorded prior to active batch {current_batch_id}"
                    )
                chosen = str(prev_row["from_batch_id"])

            if chosen == current_batch_id:
                raise LexiconRollbackError(f"Target rollback batch {chosen} is already active")

            target_row = conn.execute(
                "SELECT batch_id, checksum FROM geo_lexicon_batches WHERE batch_id = ?",
                (chosen,),
            ).fetchone()
            if target_row is None:
                raise LexiconRollbackError(f"Rollback target batch not found: {chosen}")

            conn.execute(
                "UPDATE geo_lexicon_batches SET status = 'rolled_back' WHERE batch_id = ?",
                (current_batch_id,),
            )
            conn.execute(
                "UPDATE geo_lexicon_batches SET status = 'active' WHERE batch_id = ?",
                (chosen,),
            )
            restored_snapshot = self._load_snapshot_from_conn(conn, chosen)
            conn.execute(
                """
                INSERT INTO geo_lexicon_activations (
                    action, from_batch_id, to_batch_id, checksum, reason, acted_at
                ) VALUES ('rollback', ?, ?, ?, ?, ?)
                """,
                (current_batch_id, chosen, restored_snapshot.checksum, reason, now),
            )

        self._active_snapshot = restored_snapshot
        self._vault.update_manifest(
            {
                "active_batch_id": restored_snapshot.batch_id,
                "active_checksum": restored_snapshot.checksum,
                "release_channel": restored_snapshot.release_channel,
                "entry_count": len(restored_snapshot.entries),
                "alias_count": len(restored_snapshot.alias_index),
                "rolled_back_from": current_batch_id,
            }
        )
        self._notify_listeners(restored_snapshot, "rollback")
        return RollbackOutcome(
            from_batch_id=current_batch_id,
            restored_batch_id=restored_snapshot.batch_id,
            restored_checksum=restored_snapshot.checksum,
            acted_at=now,
            reason=reason,
        )

    def list_batches(self) -> list[dict[str, Any]]:
        """List all persisted geo-lexicon batches ordered by load time."""
        with self._vault.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT batch_id, release_channel, effective_from, effective_to,
                       checksum, entry_count, alias_count, status, loaded_at
                FROM geo_lexicon_batches
                ORDER BY loaded_at ASC, batch_id ASC
                """
            ).fetchall()
            return [dict(row) for row in rows]
