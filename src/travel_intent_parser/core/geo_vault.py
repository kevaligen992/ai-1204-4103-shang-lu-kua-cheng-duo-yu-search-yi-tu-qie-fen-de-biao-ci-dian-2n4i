"""SQLite WAL vault, atomic JSON manifest writer, and custom gateway errors."""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Any, Iterator


class GatewayError(Exception):
    """Base error raised by the corporate travel intent parser gateway."""

    status_code: int = 500
    error_code: str = "GATEWAY_ERROR"

    def __init__(self, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail or {}

    def to_payload(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "message": self.message,
            "detail": self.detail,
        }


class QueryValidationError(GatewayError):
    """Raised when an incoming query payload is malformed or empty."""

    status_code: int = 400
    error_code: str = "QUERY_VALIDATION_ERROR"


class ConfigLoadError(GatewayError):
    """Raised when gateway JSON configuration cannot be loaded or validated."""

    status_code: int = 500
    error_code: str = "CONFIG_LOAD_ERROR"


class LexiconIntervalConflictError(GatewayError):
    """Raised when a geo-lexicon batch effective interval overlaps an active schedule."""

    status_code: int = 409
    error_code: str = "LEXICON_INTERVAL_CONFLICT"


class LexiconRollbackError(GatewayError):
    """Raised when a requested geo-lexicon rollback target does not exist or is invalid."""

    status_code: int = 400
    error_code: str = "LEXICON_ROLLBACK_ERROR"


class HoldConfirmationError(GatewayError):
    """Raised when a pending-confirmation hold cannot be confirmed in its current state."""

    status_code: int = 409
    error_code: str = "HOLD_CONFIRMATION_ERROR"


def utc_now_iso() -> str:
    """Return current UTC time formatted as RFC3339 seconds precision."""
    return _dt.datetime.now(tz=_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_utc(value: str) -> _dt.datetime:
    """Parse an ISO-8601 UTC timestamp string into an aware UTC datetime."""
    cleaned = value.strip()
    if not cleaned:
        raise QueryValidationError("Timestamp value must not be empty")
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        parsed = _dt.datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise QueryValidationError(f"Invalid ISO-8601 timestamp: {value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.astimezone(_dt.timezone.utc)


def canonical_sha256(payload: Any) -> str:
    """Compute a deterministic SHA-256 digest over canonical JSON encoding."""
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def write_atomic_json(target_path: Path | str, payload: Any) -> Path:
    """Persist JSON atomically via same-directory temp file and os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return dest


def load_gateway_config(config_path: Path | str | None = None) -> dict[str, Any]:
    """Load and validate the gateway JSON configuration file."""
    if config_path is None:
        env_path = os.environ.get("TRAVEL_GATEWAY_CONFIG", "")
        if env_path:
            resolved = Path(env_path)
        else:
            resolved = Path(__file__).resolve().parents[3] / "configs" / "travel_gateway.json"
    else:
        resolved = Path(config_path)
    if not resolved.is_file():
        raise ConfigLoadError(f"Gateway config file not found: {resolved}")
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigLoadError(f"Failed to parse gateway config: {resolved}") from exc
    if not isinstance(data, dict) or "service_name" not in data:
        raise ConfigLoadError(f"Invalid gateway config structure in {resolved}")
    data["_config_dir"] = str(resolved.parent)
    data["_project_root"] = str(resolved.parent.parent)
    return data


SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS geo_lexicon_batches (
        batch_id TEXT PRIMARY KEY,
        release_channel TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        effective_to TEXT NOT NULL,
        description TEXT NOT NULL,
        checksum TEXT NOT NULL,
        entry_count INTEGER NOT NULL,
        alias_count INTEGER NOT NULL,
        status TEXT NOT NULL,
        loaded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS geo_lexicon_entries (
        batch_id TEXT NOT NULL,
        canonical_id TEXT NOT NULL,
        canonical_name TEXT NOT NULL,
        city_code TEXT NOT NULL,
        city_name TEXT NOT NULL,
        country_code TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        iata_code TEXT NOT NULL,
        popularity_score REAL NOT NULL,
        aliases_json TEXT NOT NULL,
        PRIMARY KEY (batch_id, canonical_id),
        FOREIGN KEY (batch_id) REFERENCES geo_lexicon_batches(batch_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS geo_lexicon_activations (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        action TEXT NOT NULL,
        from_batch_id TEXT,
        to_batch_id TEXT NOT NULL,
        checksum TEXT NOT NULL,
        reason TEXT NOT NULL,
        acted_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS intent_parse_traces (
        trace_id TEXT PRIMARY KEY,
        raw_query TEXT NOT NULL,
        locale TEXT NOT NULL,
        policy_profile TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        lexicon_checksum TEXT NOT NULL,
        cache_status TEXT NOT NULL,
        ood_rejected INTEGER NOT NULL,
        top_confidence REAL NOT NULL,
        lineage_json TEXT NOT NULL,
        pack_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS lexicon_audit_events (
        audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL,
        previous_batch_id TEXT,
        active_batch_id TEXT NOT NULL,
        active_checksum TEXT NOT NULL,
        invalidated_cache_entries INTEGER NOT NULL,
        operator_note TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pending_confirmation_orders (
        hold_id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        raw_query TEXT NOT NULL,
        locale TEXT NOT NULL,
        policy_profile TEXT NOT NULL,
        verdict TEXT NOT NULL,
        reason_code TEXT NOT NULL,
        rationale TEXT NOT NULL,
        flight_city TEXT,
        hotel_city TEXT,
        batch_id TEXT NOT NULL,
        lexicon_checksum TEXT NOT NULL,
        trace_id TEXT NOT NULL,
        arbitration_json TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        confirmed_at TEXT,
        confirmation_batch_id TEXT,
        operator_note TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_traces_batch ON intent_parse_traces(batch_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_traces_ood ON intent_parse_traces(ood_rejected, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_batch ON lexicon_audit_events(active_batch_id, recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_confirmation_orders(status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_pending_batch ON pending_confirmation_orders(batch_id, created_at)",
)


class GeoVault:
    """Thread-safe SQLite WAL storage vault shared across lexicon and trace stores."""

    def __init__(self, db_path: Path | str, manifest_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.manifest_path = Path(manifest_path) if manifest_path else self.db_path.with_suffix(".manifest.json")
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        with self.transaction() as conn:
            for statement in SCHEMA_STATEMENTS:
                conn.execute(statement)

    @contextlib.contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a read-only style SQLite WAL connection."""
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a serialized IMMEDIATE write transaction under WAL mode."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def journal_mode(self) -> str:
        """Return the active SQLite journal mode string (expected 'wal')."""
        with self.read_connection() as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""

    def update_manifest(self, manifest_data: dict[str, Any]) -> Path:
        """Atomically persist the latest active-batch runtime manifest."""
        stamped = dict(manifest_data)
        stamped["updated_at"] = utc_now_iso()
        return write_atomic_json(self.manifest_path, stamped)
