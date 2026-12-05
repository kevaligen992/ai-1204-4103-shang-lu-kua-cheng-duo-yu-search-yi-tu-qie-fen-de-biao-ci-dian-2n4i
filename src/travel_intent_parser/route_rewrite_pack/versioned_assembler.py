"""Multi-intent rewrite pack assembly and lexicon-versioned cache invalidation (TRAP-54)."""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from dataclasses import replace
from typing import Any

from travel_intent_parser.itinerary_slots.contracts import StructuredItinerary
from travel_intent_parser.landmark_disambiguator.contracts import DisambiguationDecision
from travel_intent_parser.multilang_segmenter.contracts import SegmentationResult
from travel_intent_parser.route_rewrite_pack.contracts import (
    CacheDiagnostics,
    CacheStamp,
    RewriteClause,
    RouteRewritePack,
)
from travel_intent_parser.spell_rectifier.contracts import RectificationReport


def build_cache_key(
    raw_query: str,
    locale: str,
    policy_profile: str,
    batch_id: str,
    lexicon_checksum: str,
) -> str:
    """Compute a deterministic cache key tightly bound to lexicon batch_id and checksum (TRAP-54)."""
    normalized = " ".join(raw_query.strip().lower().split())
    material = f"{normalized}|{locale.lower()}|{policy_profile.lower()}|{batch_id}|{lexicon_checksum}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def assemble_rewrite_clauses(
    itinerary: StructuredItinerary,
    decision: DisambiguationDecision,
) -> tuple[RewriteClause, ...]:
    """Build ordered downstream search vertical rewrite clauses from structured slots."""
    if decision.ood_rejected:
        return (
            RewriteClause(
                vertical="ood_fallback",
                clause_id="clause_ood_00",
                priority=0,
                query_terms=(),
                filters={"ood_rejected": True, "reason": decision.ood_reason},
                boost_weight=0.0,
            ),
        )

    clauses: list[RewriteClause] = []
    priority = 1

    if "flight" in itinerary.intent_modes and (itinerary.origin or itinerary.destination):
        terms: list[str] = []
        filters: dict[str, Any] = {"mode": "flight", "valid_itinerary": itinerary.valid}
        if itinerary.origin:
            terms.append(itinerary.origin.iata_code or itinerary.origin.city_code)
            filters["origin_id"] = itinerary.origin.canonical_id
            filters["origin_city"] = itinerary.origin.city_code
        if itinerary.destination:
            terms.append(itinerary.destination.iata_code or itinerary.destination.city_code)
            filters["destination_id"] = itinerary.destination.canonical_id
            filters["destination_city"] = itinerary.destination.city_code
        if itinerary.dates.depart_date:
            filters["depart_date"] = itinerary.dates.depart_date
        if itinerary.dates.return_date:
            filters["return_date"] = itinerary.dates.return_date
        if itinerary.flight_numbers:
            filters["flight_numbers"] = list(itinerary.flight_numbers)
            terms.extend(itinerary.flight_numbers)
        clauses.append(
            RewriteClause(
                vertical="flight_search",
                clause_id=f"clause_flight_{priority:02d}",
                priority=priority,
                query_terms=tuple(terms),
                filters=filters,
                boost_weight=1.35,
            )
        )
        priority += 1

    if "rail" in itinerary.intent_modes and (itinerary.origin or itinerary.destination):
        rail_terms: list[str] = []
        rail_filters: dict[str, Any] = {"mode": "rail", "valid_itinerary": itinerary.valid}
        if itinerary.origin:
            rail_terms.append(itinerary.origin.canonical_name)
            rail_filters["origin_station_id"] = itinerary.origin.canonical_id
        if itinerary.destination:
            rail_terms.append(itinerary.destination.canonical_name)
            rail_filters["destination_station_id"] = itinerary.destination.canonical_id
        if itinerary.dates.depart_date:
            rail_filters["depart_date"] = itinerary.dates.depart_date
        clauses.append(
            RewriteClause(
                vertical="rail_search",
                clause_id=f"clause_rail_{priority:02d}",
                priority=priority,
                query_terms=tuple(rail_terms),
                filters=rail_filters,
                boost_weight=1.2,
            )
        )
        priority += 1

    if "hotel" in itinerary.intent_modes or itinerary.lodging.wants_hotel:
        anchor = itinerary.lodging.stay_anchor or itinerary.destination
        hotel_terms: list[str] = []
        hotel_filters: dict[str, Any] = {
            "mode": "hotel",
            "within_policy": itinerary.budget.within_policy,
            "policy_cap_cny": itinerary.budget.policy_cap_cny,
        }
        if anchor is not None:
            hotel_terms.extend([anchor.city_code, anchor.canonical_name])
            hotel_filters["anchor_id"] = anchor.canonical_id
            hotel_filters["city_code"] = anchor.city_code
        if itinerary.lodging.star_rating is not None:
            hotel_filters["min_star_rating"] = itinerary.lodging.star_rating
        if itinerary.budget.normalized_cny is not None:
            hotel_filters["requested_cap_cny"] = itinerary.budget.normalized_cny
        if itinerary.dates.depart_date:
            hotel_filters["check_in"] = itinerary.dates.depart_date
        if itinerary.dates.return_date:
            hotel_filters["check_out"] = itinerary.dates.return_date
        if itinerary.dates.nights is not None:
            hotel_filters["nights"] = itinerary.dates.nights
        clauses.append(
            RewriteClause(
                vertical="hotel_search",
                clause_id=f"clause_hotel_{priority:02d}",
                priority=priority,
                query_terms=tuple(hotel_terms),
                filters=hotel_filters,
                boost_weight=1.25,
            )
        )
        priority += 1

    # Always append corporate policy filter clause for non-OOD travel queries
    clauses.append(
        RewriteClause(
            vertical="policy_guard",
            clause_id=f"clause_policy_{priority:02d}",
            priority=priority,
            query_terms=(itinerary.policy_profile,),
            filters={
                "policy_profile": itinerary.policy_profile,
                "bookable": itinerary.valid,
                "within_policy": itinerary.budget.within_policy,
                "issue_codes": [item.code for item in itinerary.validation_issues],
            },
            boost_weight=1.0,
        )
    )
    return tuple(clauses)


def build_rewrite_pack(
    segmentation: SegmentationResult,
    rectification: RectificationReport,
    decision: DisambiguationDecision,
    itinerary: StructuredItinerary,
    policy_profile: str,
    cache_stamp: CacheStamp,
) -> RouteRewritePack:
    """Assemble an immutable RouteRewritePack from all upstream parse stages."""
    clauses = assemble_rewrite_clauses(itinerary, decision)
    disambiguated_ids = tuple(
        res.selected.canonical_id
        for res in decision.resolutions
        if res.selected is not None
    )
    canonical_query = " ".join(rectification.rectified_tokens) if rectification.rectified_tokens else segmentation.raw_text.strip()
    warnings = tuple(issue.code for issue in itinerary.validation_issues)
    pack_id = f"pack_{cache_stamp.cache_key[:12]}_g{cache_stamp.generation}"
    return RouteRewritePack(
        pack_id=pack_id,
        raw_query=segmentation.raw_text,
        canonical_query=canonical_query,
        locale=segmentation.locale,
        policy_profile=policy_profile,
        ood_rejected=decision.ood_rejected,
        ood_reason=decision.ood_reason,
        clauses=clauses,
        disambiguated_ids=disambiguated_ids,
        warnings=warnings,
        cache_stamp=cache_stamp,
    )


class VersionedRewriteCache:
    """Thread-safe LRU cache with automatic lexicon-version invalidation (TRAP-54)."""

    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries = max(8, int(max_entries))
        self._lock = threading.RLock()
        self._store: OrderedDict[str, RouteRewritePack] = OrderedDict()
        self._active_batch_id: str = ""
        self._active_checksum: str = ""
        self._generation: int = 0
        self._hits: int = 0
        self._misses: int = 0
        self._invalidations: int = 0
        self._evictions: int = 0

    def sync_lexicon_version(self, batch_id: str, checksum: str) -> int:
        """Purge cached entries when active dictionary batch_id or checksum changes (TRAP-54)."""
        with self._lock:
            if self._active_batch_id == batch_id and self._active_checksum == checksum:
                return 0
            purged = len(self._store)
            self._store.clear()
            self._active_batch_id = batch_id
            self._active_checksum = checksum
            self._generation += 1
            self._invalidations += purged
            return purged

    def get(self, cache_key: str, expected_batch_id: str, expected_checksum: str) -> RouteRewritePack | None:
        """Fetch a cached pack only if its lexicon batch_id and checksum exactly match active state."""
        with self._lock:
            if expected_batch_id != self._active_batch_id or expected_checksum != self._active_checksum:
                self.sync_lexicon_version(expected_batch_id, expected_checksum)
                self._misses += 1
                return None

            cached = self._store.get(cache_key)
            if cached is None:
                self._misses += 1
                return None
            if (
                cached.cache_stamp.batch_id != expected_batch_id
                or cached.cache_stamp.lexicon_checksum != expected_checksum
            ):
                del self._store[cache_key]
                self._invalidations += 1
                self._misses += 1
                return None

            self._store.move_to_end(cache_key)
            self._hits += 1
            hit_stamp = replace(cached.cache_stamp, cache_status="HIT")
            return replace(cached, cache_stamp=hit_stamp)

    def put(self, pack: RouteRewritePack) -> None:
        """Insert a freshly assembled pack into the version-stamped LRU cache."""
        with self._lock:
            key = pack.cache_stamp.cache_key
            if key in self._store:
                self._store.move_to_end(key)
            self._store[key] = pack
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)
                self._evictions += 1

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def diagnostics(self) -> CacheDiagnostics:
        """Return live cache hit/miss/invalidation/eviction counters."""
        with self._lock:
            return CacheDiagnostics(
                active_batch_id=self._active_batch_id,
                active_checksum=self._active_checksum,
                generation=self._generation,
                current_size=len(self._store),
                max_entries=self._max_entries,
                hits=self._hits,
                misses=self._misses,
                invalidations=self._invalidations,
                evictions=self._evictions,
            )
