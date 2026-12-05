"""Service facade for version-aware travel query rewrite pack assembly."""

from __future__ import annotations

from travel_intent_parser.geo_lexicon_hotload.contracts import LexiconSnapshot
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService
from travel_intent_parser.itinerary_slots.contracts import StructuredItinerary
from travel_intent_parser.landmark_disambiguator.contracts import DisambiguationDecision
from travel_intent_parser.multilang_segmenter.contracts import SegmentationResult
from travel_intent_parser.route_rewrite_pack.contracts import (
    CacheDiagnostics,
    CacheStamp,
    RouteRewritePack,
)
from travel_intent_parser.route_rewrite_pack.versioned_assembler import (
    VersionedRewriteCache,
    build_cache_key,
    build_rewrite_pack,
)
from travel_intent_parser.spell_rectifier.contracts import RectificationReport


class RouteRewritePackService:
    """Assembles multi-intent rewrite packs with automatic lexicon-version cache invalidation."""

    def __init__(
        self,
        lexicon_service: GeoLexiconHotloadService,
        max_cache_entries: int = 256,
    ) -> None:
        self._lexicon_service = lexicon_service
        self._cache = VersionedRewriteCache(max_entries=max_cache_entries)
        self._last_invalidated_count: int = 0
        self._lexicon_service.register_listener(self._on_lexicon_change)
        try:
            snap = self._lexicon_service.active_snapshot()
            self._cache.sync_lexicon_version(snap.batch_id, snap.checksum)
        except Exception:
            pass

    def _on_lexicon_change(self, snapshot: LexiconSnapshot, event_type: str) -> None:
        """Invalidate stale rewrite cache entries immediately upon hotload or rollback."""
        _ = event_type
        self._last_invalidated_count = self._cache.sync_lexicon_version(
            snapshot.batch_id, snapshot.checksum
        )

    @property
    def last_invalidated_count(self) -> int:
        return self._last_invalidated_count

    def lookup_cached(
        self,
        raw_query: str,
        locale: str,
        policy_profile: str,
        snapshot: LexiconSnapshot | None = None,
    ) -> RouteRewritePack | None:
        """Check whether a version-valid cached rewrite pack already exists."""
        active = snapshot or self._lexicon_service.active_snapshot()
        key = build_cache_key(
            raw_query=raw_query,
            locale=locale,
            policy_profile=policy_profile,
            batch_id=active.batch_id,
            lexicon_checksum=active.checksum,
        )
        return self._cache.get(key, active.batch_id, active.checksum)

    def assemble(
        self,
        segmentation: SegmentationResult,
        rectification: RectificationReport,
        decision: DisambiguationDecision,
        itinerary: StructuredItinerary,
        policy_profile: str = "corp_standard_2026",
        use_cache: bool = True,
        snapshot: LexiconSnapshot | None = None,
    ) -> RouteRewritePack:
        """Build or fetch a version-stamped multi-intent RouteRewritePack."""
        active = snapshot or self._lexicon_service.active_snapshot()
        self._cache.sync_lexicon_version(active.batch_id, active.checksum)
        key = build_cache_key(
            raw_query=segmentation.raw_text,
            locale=segmentation.locale,
            policy_profile=policy_profile,
            batch_id=active.batch_id,
            lexicon_checksum=active.checksum,
        )
        if use_cache:
            cached = self._cache.get(key, active.batch_id, active.checksum)
            if cached is not None:
                return cached

        stamp = CacheStamp(
            cache_key=key,
            batch_id=active.batch_id,
            lexicon_checksum=active.checksum,
            cache_status="MISS" if use_cache else "BYPASS",
            generation=self._cache.generation,
        )
        pack = build_rewrite_pack(
            segmentation=segmentation,
            rectification=rectification,
            decision=decision,
            itinerary=itinerary,
            policy_profile=policy_profile,
            cache_stamp=stamp,
        )
        if use_cache:
            self._cache.put(pack)
        return pack

    def cache_diagnostics(self) -> CacheDiagnostics:
        """Expose current cache generation, size, hit/miss, and invalidation metrics."""
        return self._cache.diagnostics()
