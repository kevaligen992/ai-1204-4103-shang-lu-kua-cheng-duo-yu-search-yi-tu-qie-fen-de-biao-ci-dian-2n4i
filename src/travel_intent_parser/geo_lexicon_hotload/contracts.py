"""Public data contracts for hot-reloadable travel geo-lexicon batches."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class GeoAliasEntry:
    """Single canonical landmark, airport, rail hub, or city with multilingual aliases."""

    canonical_id: str
    canonical_name: str
    city_code: str
    city_name: str
    country_code: str
    entity_type: str
    iata_code: str
    popularity_score: float
    aliases: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_id": self.canonical_id,
            "canonical_name": self.canonical_name,
            "city_code": self.city_code,
            "city_name": self.city_name,
            "country_code": self.country_code,
            "entity_type": self.entity_type,
            "iata_code": self.iata_code,
            "popularity_score": round(self.popularity_score, 4),
            "aliases": list(self.aliases),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> GeoAliasEntry:
        aliases_raw = raw.get("aliases") or []
        return cls(
            canonical_id=str(raw["canonical_id"]).strip(),
            canonical_name=str(raw["canonical_name"]).strip(),
            city_code=str(raw["city_code"]).strip().upper(),
            city_name=str(raw["city_name"]).strip(),
            country_code=str(raw["country_code"]).strip().upper(),
            entity_type=str(raw["entity_type"]).strip().lower(),
            iata_code=str(raw.get("iata_code", "")).strip().upper(),
            popularity_score=float(raw.get("popularity_score", 5.0)),
            aliases=tuple(str(item) for item in aliases_raw),
        )


@dataclass(frozen=True)
class LexiconBatchSpec:
    """Versioned geo-lexicon release batch payload with effective time window."""

    batch_id: str
    release_channel: str
    effective_from: str
    effective_to: str
    description: str
    entries: tuple[GeoAliasEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "release_channel": self.release_channel,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "description": self.description,
            "entries": [entry.to_dict() for entry in self.entries],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> LexiconBatchSpec:
        entries_raw = raw.get("entries") or []
        return cls(
            batch_id=str(raw["batch_id"]).strip(),
            release_channel=str(raw.get("release_channel", "prod_corporate")).strip(),
            effective_from=str(raw["effective_from"]).strip(),
            effective_to=str(raw["effective_to"]).strip(),
            description=str(raw.get("description", "")).strip(),
            entries=tuple(GeoAliasEntry.from_dict(item) for item in entries_raw),
        )


@dataclass(frozen=True)
class LexiconSnapshot:
    """Immutable active snapshot consumed by rectifier, disambiguator, and rewriter."""

    batch_id: str
    release_channel: str
    effective_from: str
    effective_to: str
    checksum: str
    entries: tuple[GeoAliasEntry, ...]
    by_id: dict[str, GeoAliasEntry] = field(default_factory=dict)
    alias_index: dict[str, tuple[str, ...]] = field(default_factory=dict)
    city_code_index: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def lookup_alias(self, normalized_alias: str) -> list[GeoAliasEntry]:
        """Return deterministically ordered candidate entries matching a normalized alias."""
        ids = self.alias_index.get(normalized_alias, ())
        return [self.by_id[cid] for cid in ids if cid in self.by_id]

    def all_normalized_aliases(self) -> tuple[str, ...]:
        """Return sorted tuple of all normalized aliases in this snapshot."""
        return tuple(sorted(self.alias_index.keys()))

    def to_summary(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "release_channel": self.release_channel,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "checksum": self.checksum,
            "entry_count": len(self.entries),
            "alias_count": len(self.alias_index),
        }


@dataclass(frozen=True)
class ActivationAudit:
    """Result returned after hot-loading and activating a dictionary batch."""

    batch_id: str
    previous_batch_id: str | None
    checksum: str
    entry_count: int
    alias_count: int
    acted_at: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "previous_batch_id": self.previous_batch_id,
            "checksum": self.checksum,
            "entry_count": self.entry_count,
            "alias_count": self.alias_count,
            "acted_at": self.acted_at,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RollbackOutcome:
    """Result returned after rolling back active lexicon state to an earlier batch."""

    from_batch_id: str
    restored_batch_id: str
    restored_checksum: str
    acted_at: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_batch_id": self.from_batch_id,
            "restored_batch_id": self.restored_batch_id,
            "restored_checksum": self.restored_checksum,
            "acted_at": self.acted_at,
            "reason": self.reason,
        }
