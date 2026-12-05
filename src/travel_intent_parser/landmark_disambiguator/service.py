"""Service facade for city-landmark disambiguation and OOD gating."""

from __future__ import annotations

from travel_intent_parser.geo_lexicon_hotload.contracts import GeoAliasEntry, LexiconSnapshot
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService
from travel_intent_parser.landmark_disambiguator.calibrated_scorer import (
    evaluate_ood_rejection,
    score_and_calibrate_candidates,
)
from travel_intent_parser.landmark_disambiguator.contracts import (
    CalibrationConfig,
    DisambiguationDecision,
    MentionResolution,
)
from travel_intent_parser.multilang_segmenter.contracts import (
    CharSpan,
    ScriptCategory,
    SegmentationResult,
)
from travel_intent_parser.spell_rectifier.contracts import RectificationReport, TokenCorrection

AIR_CUES = frozenset({"飞", "机票", "航班", "机场", "fly", "flight", "airport", "空港"})
RAIL_CUES = frozenset({"高铁", "火车", "动车", "火车站", "高铁站", "rail", "train", "station", "駅"})
HOTEL_CUES = frozenset({"酒店", "商务酒店", "住", "附近", "hotel", "stay", "nearby", "ホテル"})

COUNTRY_CONTEXT_HINTS: dict[str, str] = {
    "silicon valley": "US",
    "california": "US",
    "usa": "US",
    "us": "US",
    "costa rica": "CR",
    "japan": "JP",
    "日本": "JP",
    "singapore": "SG",
    "新加坡": "SG",
    "中国": "CN",
}


class LandmarkDisambiguatorService:
    """Disambiguates multilingual landmark mentions using live geo-lexicon snapshots."""

    def __init__(
        self,
        lexicon_service: GeoLexiconHotloadService,
        config: CalibrationConfig | None = None,
    ) -> None:
        self._lexicon_service = lexicon_service
        self._config = config or CalibrationConfig()

    @property
    def config(self) -> CalibrationConfig:
        return self._config

    def _collect_context_signals(
        self,
        active_items: list[TokenCorrection],
        snapshot: LexiconSnapshot,
    ) -> tuple[set[str], set[str], set[str]]:
        context_cities: set[str] = set()
        context_countries: set[str] = set()
        preferred_types: set[str] = set()

        texts = [item.rectified_text for item in active_items]
        joined = " ".join(texts)

        for phrase, country_code in COUNTRY_CONTEXT_HINTS.items():
            if phrase in joined:
                context_countries.add(country_code)

        for text in texts:
            if text in AIR_CUES:
                preferred_types.add("airport")
            if text in RAIL_CUES:
                preferred_types.add("rail_station")
            if text in HOTEL_CUES:
                preferred_types.add("landmark")
            # Unambiguous single-city matches contribute city context to resolve ambiguous landmarks
            matches = snapshot.lookup_alias(text)
            if matches:
                cities = {m.city_code for m in matches}
                if len(cities) == 1:
                    context_cities.update(cities)
                countries = {m.country_code for m in matches}
                if len(countries) == 1:
                    context_countries.update(countries)
        return context_cities, context_countries, preferred_types

    def _extract_mentions(
        self,
        active_items: list[TokenCorrection],
        snapshot: LexiconSnapshot,
    ) -> list[tuple[str, tuple[int, ...], CharSpan, float, list[GeoAliasEntry]]]:
        """Match longest-first (bigram then unigram) alias mentions against active lexicon."""
        mentions: list[tuple[str, tuple[int, ...], CharSpan, float, list[GeoAliasEntry]]] = []
        idx = 0
        total = len(active_items)
        while idx < total:
            matched = False
            if idx + 1 < total:
                bigram_space = f"{active_items[idx].rectified_text} {active_items[idx + 1].rectified_text}"
                bigram_tight = f"{active_items[idx].rectified_text}{active_items[idx + 1].rectified_text}"
                for phrase in (bigram_space, bigram_tight):
                    entries = snapshot.lookup_alias(phrase)
                    if entries:
                        span = CharSpan(
                            start=active_items[idx].span.start,
                            end=active_items[idx + 1].span.end,
                        )
                        avg_cost = 0.5 * (active_items[idx].edit_cost + active_items[idx + 1].edit_cost)
                        mentions.append(
                            (
                                phrase,
                                (active_items[idx].token_index, active_items[idx + 1].token_index),
                                span,
                                avg_cost,
                                entries,
                            )
                        )
                        idx += 2
                        matched = True
                        break
            if matched:
                continue

            item = active_items[idx]
            entries = snapshot.lookup_alias(item.rectified_text)
            if entries:
                mentions.append(
                    (
                        item.rectified_text,
                        (item.token_index,),
                        item.span,
                        item.edit_cost,
                        entries,
                    )
                )
            idx += 1
        return mentions

    def disambiguate(
        self,
        segmentation: SegmentationResult,
        rectification: RectificationReport,
        snapshot: LexiconSnapshot | None = None,
        override_logits: dict[str, float] | None = None,
        temperature: float | None = None,
    ) -> DisambiguationDecision:
        """Resolve all landmark mentions with calibrated probabilities and OOD gating."""
        active = snapshot or self._lexicon_service.active_snapshot()
        eff_config = (
            CalibrationConfig(
                temperature=temperature,
                ood_confidence_threshold=self._config.ood_confidence_threshold,
                ood_energy_threshold=self._config.ood_energy_threshold,
                min_travel_signal_score=self._config.min_travel_signal_score,
                city_context_bonus=self._config.city_context_bonus,
                type_alignment_bonus=self._config.type_alignment_bonus,
                popularity_weight=self._config.popularity_weight,
            )
            if temperature is not None
            else self._config
        )

        active_items = [item for item in rectification.corrections if not item.repetition_suppressed]
        context_cities, context_countries, preferred_types = self._collect_context_signals(active_items, active)
        raw_mentions = self._extract_mentions(active_items, active)

        resolutions: list[MentionResolution] = []
        for mention_text, token_indices, span, edit_cost, entries in raw_mentions:
            # Exclude self-city boost when mention itself is ambiguous across cities unless another token supplies it
            mention_cities = {e.city_code for e in entries}
            effective_cities = context_cities if len(mention_cities) > 1 else context_cities
            candidates, top_conf, free_energy, margin = score_and_calibrate_candidates(
                entries=entries,
                context_cities=effective_cities,
                context_countries=context_countries,
                preferred_entity_types=preferred_types,
                spell_edit_cost=edit_cost,
                config=eff_config,
                override_logits=override_logits,
            )
            selected = candidates[0] if candidates else None
            ambiguous = len(candidates) > 1 and margin < 0.15
            resolutions.append(
                MentionResolution(
                    mention_text=mention_text,
                    token_indices=token_indices,
                    span=span,
                    selected=selected,
                    candidates=candidates,
                    top_confidence=top_conf,
                    free_energy=free_energy,
                    margin=margin,
                    ambiguous=ambiguous,
                )
            )

        content_tokens = segmentation.content_tokens()
        cue_hits = sum(
            1
            for tok in content_tokens
            if tok.is_travel_cue
            or tok.category
            in (ScriptCategory.IATA_CODE, ScriptCategory.DATE_EXPR, ScriptCategory.CURRENCY_EXPR, ScriptCategory.STAR_EXPR)
        )
        travel_signal_score = round(
            min(1.0, (cue_hits + len(resolutions)) / max(1, len(content_tokens))),
            4,
        )

        if resolutions:
            max_conf = max(res.top_confidence for res in resolutions)
            mean_energy = sum(res.free_energy for res in resolutions) / len(resolutions)
        else:
            max_conf = 0.0
            mean_energy = 1.0

        ood_rejected, ood_reason = evaluate_ood_rejection(
            resolution_count=len(resolutions),
            top_confidence=max_conf,
            mean_free_energy=mean_energy,
            travel_signal_score=travel_signal_score,
            config=eff_config,
        )

        return DisambiguationDecision(
            batch_id=active.batch_id,
            lexicon_checksum=active.checksum,
            temperature=eff_config.temperature,
            resolutions=tuple(resolutions),
            ood_rejected=ood_rejected,
            ood_reason=ood_reason,
            travel_signal_score=travel_signal_score,
            top_confidence=round(max_conf, 6),
            mean_free_energy=round(mean_energy, 6),
            context_cities=tuple(sorted(context_cities)),
        )
