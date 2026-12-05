"""Order-independent alias canonicalization (TRAP-22) and interval conflict guard (TRAP-25)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable

from travel_intent_parser.core.geo_vault import (
    LexiconIntervalConflictError,
    QueryValidationError,
    canonical_sha256,
    parse_iso_utc,
)
from travel_intent_parser.geo_lexicon_hotload.contracts import (
    GeoAliasEntry,
    LexiconBatchSpec,
    LexiconSnapshot,
)

ENTITY_TYPE_RANK: dict[str, int] = {
    "airport": 0,
    "rail_station": 1,
    "landmark": 2,
    "city": 3,
}

WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class ScheduledInterval:
    """Effective half-open window [effective_from, effective_to) for a stored batch."""

    batch_id: str
    release_channel: str
    effective_from: str
    effective_to: str
    status: str


def normalize_alias_key(raw_alias: str) -> str:
    """Normalize an alias string deterministically via NFKC, lowercase, and space collapse."""
    nfkc = unicodedata.normalize("NFKC", raw_alias)
    collapsed = WHITESPACE_RE.sub(" ", nfkc).strip().lower()
    return collapsed


def _entity_sort_key(entry: GeoAliasEntry) -> tuple[float, int, str]:
    """Strict total order for disambiguation candidate lists under a shared alias."""
    type_rank = ENTITY_TYPE_RANK.get(entry.entity_type, 9)
    return (-round(entry.popularity_score, 4), type_rank, entry.canonical_id)


def canonicalize_entries_order_independent(
    entries: Iterable[GeoAliasEntry],
) -> tuple[tuple[GeoAliasEntry, ...], dict[str, tuple[str, ...]], dict[str, tuple[str, ...]], str]:
    """Merge and sort geo entries so output index and checksum are permutation-invariant (TRAP-22)."""
    grouped: dict[str, list[GeoAliasEntry]] = {}
    for entry in entries:
        cid = entry.canonical_id.strip()
        if not cid:
            raise QueryValidationError("GeoAliasEntry canonical_id must not be empty")
        grouped.setdefault(cid, []).append(entry)

    canonical_entries: list[GeoAliasEntry] = []
    for cid in sorted(grouped.keys()):
        records = grouped[cid]
        # Deterministic representative selection independent of input order
        ordered_records = sorted(
            records,
            key=lambda item: (
                -round(item.popularity_score, 4),
                ENTITY_TYPE_RANK.get(item.entity_type.lower(), 9),
                item.canonical_name,
                item.city_code,
                item.iata_code,
            ),
        )
        primary = ordered_records[0]
        merged_aliases: set[str] = set()
        for rec in ordered_records:
            for alias in rec.aliases:
                norm = normalize_alias_key(alias)
                if norm:
                    merged_aliases.add(norm)
            for implicit in (rec.canonical_name, rec.iata_code, rec.city_name):
                norm_imp = normalize_alias_key(implicit)
                if norm_imp and (implicit == rec.canonical_name or implicit == rec.iata_code):
                    merged_aliases.add(norm_imp)

        max_popularity = max(round(rec.popularity_score, 4) for rec in ordered_records)
        canonical_entries.append(
            GeoAliasEntry(
                canonical_id=cid,
                canonical_name=primary.canonical_name,
                city_code=primary.city_code.upper(),
                city_name=primary.city_name,
                country_code=primary.country_code.upper(),
                entity_type=primary.entity_type.lower(),
                iata_code=primary.iata_code.upper(),
                popularity_score=max_popularity,
                aliases=tuple(sorted(merged_aliases)),
            )
        )

    by_id = {entry.canonical_id: entry for entry in canonical_entries}

    raw_alias_map: dict[str, set[str]] = {}
    raw_city_map: dict[str, set[str]] = {}
    for entry in canonical_entries:
        raw_city_map.setdefault(entry.city_code, set()).add(entry.canonical_id)
        for alias in entry.aliases:
            raw_alias_map.setdefault(alias, set()).add(entry.canonical_id)

    alias_index: dict[str, tuple[str, ...]] = {}
    for alias in sorted(raw_alias_map.keys()):
        sorted_ids = sorted(raw_alias_map[alias], key=lambda cid: _entity_sort_key(by_id[cid]))
        alias_index[alias] = tuple(sorted_ids)

    city_index: dict[str, tuple[str, ...]] = {}
    for city_code in sorted(raw_city_map.keys()):
        sorted_ids = sorted(raw_city_map[city_code], key=lambda cid: _entity_sort_key(by_id[cid]))
        city_index[city_code] = tuple(sorted_ids)

    canonical_payload = {
        "entries": [entry.to_dict() for entry in canonical_entries],
        "alias_index": {k: list(v) for k, v in alias_index.items()},
    }
    checksum = canonical_sha256(canonical_payload)
    return tuple(canonical_entries), alias_index, city_index, checksum


def validate_effective_interval(
    candidate: LexiconBatchSpec,
    existing_intervals: Iterable[ScheduledInterval],
) -> None:
    """Reject empty/inverted or overlapping half-open effective intervals in same channel (TRAP-25)."""
    if not candidate.batch_id.strip():
        raise QueryValidationError("Lexicon batch_id must not be empty")
    if not candidate.entries:
        raise QueryValidationError("Lexicon batch must contain at least one geo entry")

    cand_start = parse_iso_utc(candidate.effective_from)
    cand_end = parse_iso_utc(candidate.effective_to)
    if cand_start >= cand_end:
        raise LexiconIntervalConflictError(
            f"Batch {candidate.batch_id} has invalid interval [{candidate.effective_from}, {candidate.effective_to})",
            detail={
                "batch_id": candidate.batch_id,
                "effective_from": candidate.effective_from,
                "effective_to": candidate.effective_to,
            },
        )

    for existing in existing_intervals:
        if existing.batch_id == candidate.batch_id:
            raise LexiconIntervalConflictError(
                f"Batch ID {candidate.batch_id} already exists in registry",
                detail={"conflicting_batch_id": existing.batch_id},
            )
        if existing.release_channel != candidate.release_channel:
            continue
        if existing.status in ("rolled_back", "retired"):
            continue
        ex_start = parse_iso_utc(existing.effective_from)
        ex_end = parse_iso_utc(existing.effective_to)
        # Half-open [cand_start, cand_end) overlaps [ex_start, ex_end) iff cand_start < ex_end and ex_start < cand_end
        if cand_start < ex_end and ex_start < cand_end:
            overlap_start = max(cand_start, ex_start).isoformat().replace("+00:00", "Z")
            overlap_end = min(cand_end, ex_end).isoformat().replace("+00:00", "Z")
            raise LexiconIntervalConflictError(
                f"Batch {candidate.batch_id} effective interval overlaps {existing.batch_id} "
                f"in channel {candidate.release_channel} over [{overlap_start}, {overlap_end})",
                detail={
                    "candidate_batch_id": candidate.batch_id,
                    "conflicting_batch_id": existing.batch_id,
                    "release_channel": candidate.release_channel,
                    "overlap_from": overlap_start,
                    "overlap_to": overlap_end,
                },
            )


def build_lexicon_snapshot(spec: LexiconBatchSpec) -> LexiconSnapshot:
    """Compile a canonical, immutable LexiconSnapshot from a validated batch spec."""
    entries, alias_index, city_index, checksum = canonicalize_entries_order_independent(spec.entries)
    by_id = {entry.canonical_id: entry for entry in entries}
    return LexiconSnapshot(
        batch_id=spec.batch_id,
        release_channel=spec.release_channel,
        effective_from=spec.effective_from,
        effective_to=spec.effective_to,
        checksum=checksum,
        entries=entries,
        by_id=by_id,
        alias_index=alias_index,
        city_code_index=city_index,
    )
