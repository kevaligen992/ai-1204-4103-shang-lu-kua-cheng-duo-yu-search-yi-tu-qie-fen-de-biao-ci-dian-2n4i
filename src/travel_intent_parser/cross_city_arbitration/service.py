"""Service facade for cross-city flight-versus-hotel consistency arbitration (M8).

Decision order (first applicable rule wins):

1. OOD-gated query                -> OOD_BLOCKED
2. Multi-city ambiguous mention
   not resolvable by itinerary    -> BLOCKED_AMBIGUOUS (never auto-order)
3. Flight city == hotel city      -> CONSISTENT
4. Cross-city conflict, weighted:
   - explicit stay anchor AND
     (ground-transfer leg OR multi-night stay OR second independent hotel-city
     corroboration)                -> HOTEL_CITY_AUTHORITATIVE (keep hotel city)
   - hotel anchor merely mirrors the flight destination with no independent
     stay evidence                -> FLIGHT_CITY_AUTHORITATIVE (filter by flight city)
   - otherwise                    -> PENDING_CONFIRMATION (hold, no auto-order)
"""

from __future__ import annotations

from travel_intent_parser.cross_city_arbitration.contracts import (
    EVIDENCE_EXPLICIT_STAY_ANCHOR,
    EVIDENCE_FLIGHT_DESTINATION,
    EVIDENCE_FLIGHT_NUMBER,
    EVIDENCE_GROUND_TRANSFER_LEG,
    EVIDENCE_HOTEL_NAMED_CITY,
    EVIDENCE_MULTI_CITY_AMBIGUITY,
    EVIDENCE_MULTI_NIGHT_STAY,
    EVIDENCE_OOD_REJECTION,
    EVIDENCE_RAIL_ARRIVAL,
    EVIDENCE_STAY_ANCHOR_FALLBACK,
    VERDICT_BLOCKED_AMBIGUOUS,
    VERDICT_CONSISTENT,
    VERDICT_FLIGHT_CITY_AUTHORITATIVE,
    VERDICT_HOTEL_CITY_AUTHORITATIVE,
    VERDICT_OOD_BLOCKED,
    VERDICT_PENDING_CONFIRMATION,
    ArbitrationEvidence,
    CrossCityArbitration,
    HotelFilterDirective,
)
from travel_intent_parser.geo_lexicon_hotload.contracts import LexiconSnapshot
from travel_intent_parser.itinerary_slots.contracts import StructuredItinerary
from travel_intent_parser.landmark_disambiguator.contracts import (
    DisambiguationDecision,
    MentionResolution,
)
from travel_intent_parser.multilang_segmenter.contracts import SegmentationResult

# Tokens that explicitly bind the following mention to the lodging/hotel context.
STAY_BINDING_CUES = frozenset(
    {"住", "酒店", "商务酒店", "附近", "宾馆", "hotel", "stay", "inn", "ホテル", "宿泊"}
)
# Tokens describing an onward ground-transfer leg after the flight lands.
GROUND_TRANSFER_CUES = frozenset(
    {
        "新干线",
        "高铁",
        "动车",
        "火车",
        "接驳",
        "转机",
        "换乘",
        "大巴",
        "shinkansen",
        "rail",
        "train",
        "transfer",
        "transit",
    }
)
# Explicit hotel-booking verbs that make a separately named city a lodging fact.
HOTEL_BOOKING_CUES = frozenset({"订", "预订", "预定", "book", "booking", "reserve"})


class CrossCityArbitrationService:
    """Adjudicates which city must drive hotel filtering on mixed-city itineraries."""

    def arbitrate(
        self,
        segmentation: SegmentationResult,
        decision: DisambiguationDecision,
        itinerary: StructuredItinerary,
        snapshot: LexiconSnapshot,
    ) -> CrossCityArbitration:
        """Produce an evidence-backed cross-city ruling for one parsed query."""
        _ = snapshot  # batch identity is stamped below; snapshot drives upstream M4
        raw_text = segmentation.raw_text
        batch_id = decision.batch_id
        checksum = decision.lexicon_checksum

        if decision.ood_rejected:
            evidence = (
                ArbitrationEvidence(
                    code=EVIDENCE_OOD_REJECTION,
                    strength=1.0,
                    description=f"OOD gate rejected query: {decision.ood_reason}",
                ),
            )
            return self._build(
                verdict=VERDICT_OOD_BLOCKED,
                bookable=False,
                flight_city=None,
                hotel_city=None,
                anchor_city=None,
                evidence=evidence,
                directive=HotelFilterDirective(
                    action="BLOCK",
                    city_code=None,
                    anchor_id=None,
                    reason="OOD-gated query cannot produce any booking directive",
                    split_order_allowed=False,
                ),
                rationale="查询被 OOD 门控拒绝，不产生任何机酒下单依据。",
                ambiguous=(),
                batch_id=batch_id,
                checksum=checksum,
            )

        evidence: list[ArbitrationEvidence] = []
        ambiguous_mentions = self._blocking_ambiguous_mentions(segmentation, decision, itinerary)
        if ambiguous_mentions:
            for surface in ambiguous_mentions:
                evidence.append(
                    ArbitrationEvidence(
                        code=EVIDENCE_MULTI_CITY_AMBIGUITY,
                        strength=1.0,
                        description=(
                            f"地标 '{surface}' 在多个城市存在同名实体，"
                            "行程内无足够上下文消解，禁止自动下单"
                        ),
                        surface=surface,
                    )
                )
            anchor_city = (
                itinerary.lodging.stay_anchor.city_code
                if itinerary.lodging.stay_anchor is not None
                else None
            )
            return self._build(
                verdict=VERDICT_BLOCKED_AMBIGUOUS,
                bookable=False,
                flight_city=self._flight_city(itinerary),
                hotel_city=anchor_city,
                anchor_city=anchor_city,
                evidence=tuple(evidence),
                directive=HotelFilterDirective(
                    action="BLOCK",
                    city_code=None,
                    anchor_id=None,
                    reason="Multi-city ambiguous landmark cannot be resolved by itinerary",
                    split_order_allowed=False,
                ),
                rationale=(
                    f"地标 {list(ambiguous_mentions)} 在多城间存在歧义且无法由行程消解，"
                    "须人工确认城市后方可下单。"
                ),
                ambiguous=tuple(ambiguous_mentions),
                batch_id=batch_id,
                checksum=checksum,
            )

        flight_city, flight_evidence = self._collect_flight_evidence(segmentation, itinerary)
        evidence.extend(flight_evidence)

        stay_binding, hotel_city, hotel_evidence = self._collect_hotel_evidence(
            segmentation, decision, itinerary, raw_text
        )
        evidence.extend(hotel_evidence)

        anchor = itinerary.lodging.stay_anchor
        anchor_city = anchor.city_code if anchor is not None else None
        anchor_id = anchor.canonical_id if anchor is not None else None

        # No conflict: both sides point at the same city, or one side is missing.
        if flight_city is not None and hotel_city is not None and flight_city == hotel_city:
            return self._build(
                verdict=VERDICT_CONSISTENT,
                bookable=itinerary.valid,
                flight_city=flight_city,
                hotel_city=hotel_city,
                anchor_city=anchor_city,
                evidence=tuple(evidence),
                directive=HotelFilterDirective(
                    action="AS_PACK",
                    city_code=hotel_city,
                    anchor_id=anchor_id,
                    reason="Flight landing city and hotel city agree",
                    split_order_allowed=False,
                ),
                rationale="机票落点城市与酒店入住城市一致，按原改写包正常下单。",
                ambiguous=(),
                batch_id=batch_id,
                checksum=checksum,
            )
        if flight_city is None or hotel_city is None:
            only_city = flight_city or hotel_city
            return self._build(
                verdict=VERDICT_CONSISTENT,
                bookable=itinerary.valid,
                flight_city=flight_city,
                hotel_city=hotel_city,
                anchor_city=anchor_city,
                evidence=tuple(evidence),
                directive=HotelFilterDirective(
                    action="AS_PACK",
                    city_code=only_city,
                    anchor_id=anchor_id,
                    reason="Only one geo side present; no cross-city conflict",
                    split_order_allowed=False,
                ),
                rationale="行程仅确认一端城市，不存在跨城冲突，按原改写包处理。",
                ambiguous=(),
                batch_id=batch_id,
                checksum=checksum,
            )

        # --- Genuine cross-city conflict ------------------------------------
        has_ground = any(e.code == EVIDENCE_GROUND_TRANSFER_LEG for e in hotel_evidence)
        has_nights = any(e.code == EVIDENCE_MULTI_NIGHT_STAY for e in hotel_evidence)
        has_named_city = any(e.code == EVIDENCE_HOTEL_NAMED_CITY for e in hotel_evidence)
        has_fallback = any(e.code == EVIDENCE_STAY_ANCHOR_FALLBACK for e in hotel_evidence)
        independent_hotel_corroboration = has_named_city or has_ground or has_nights

        if stay_binding and independent_hotel_corroboration and not has_fallback:
            return self._build(
                verdict=VERDICT_HOTEL_CITY_AUTHORITATIVE,
                bookable=itinerary.valid,
                flight_city=flight_city,
                hotel_city=hotel_city,
                anchor_city=anchor_city,
                evidence=tuple(evidence),
                directive=HotelFilterDirective(
                    action="APPLY_HOTEL_CITY",
                    city_code=hotel_city,
                    anchor_id=anchor_id,
                    reason=(
                        "Explicit stay anchor confirmed by ground-transfer/multi-night/"
                        "independent hotel-city evidence; keep hotel city in one order package"
                    ),
                    split_order_allowed=False,
                ),
                rationale=(
                    f"酒店入住地 {hotel_city} 由显式住宿锚点及可确认停留依据支撑，"
                    f"裁定以酒店城市 {hotel_city} 为准统一出单，机票落点 {flight_city} 仅作为航段信息保留。"
                ),
                ambiguous=(),
                batch_id=batch_id,
                checksum=checksum,
            )

        if has_fallback:
            return self._build(
                verdict=VERDICT_FLIGHT_CITY_AUTHORITATIVE,
                bookable=itinerary.valid,
                flight_city=flight_city,
                hotel_city=hotel_city,
                anchor_city=anchor_city,
                evidence=tuple(evidence),
                directive=HotelFilterDirective(
                    action="APPLY_FLIGHT_CITY",
                    city_code=flight_city,
                    anchor_id=None,
                    reason=(
                        "Hotel anchor is a fallback copy of the flight destination with no "
                        "independent stay evidence; filter hotels by flight landing city"
                    ),
                    split_order_allowed=False,
                ),
                rationale=(
                    f"酒店锚点仅由机票落点 {flight_city} 回退生成、无独立住宿依据，"
                    f"裁定按机票城市 {flight_city} 筛选酒店，避免订房落入错误城市。"
                ),
                ambiguous=(),
                batch_id=batch_id,
                checksum=checksum,
            )

        return self._build(
            verdict=VERDICT_PENDING_CONFIRMATION,
            bookable=False,
            flight_city=flight_city,
            hotel_city=hotel_city,
            anchor_city=anchor_city,
            evidence=tuple(evidence),
            directive=HotelFilterDirective(
                action="HOLD",
                city_code=None,
                anchor_id=anchor_id,
                reason=(
                    "Cross-city conflict with insufficient confirmable stay evidence; "
                    "manual confirmation required before any hotel filter is applied"
                ),
                split_order_allowed=False,
            ),
            rationale=(
                f"机票落点 {flight_city} 与酒店城市 {hotel_city} 不同城，"
                "但行程内可确认停留依据不足，生成待确认单，禁止自动下单或拆单。"
            ),
            ambiguous=(),
            batch_id=batch_id,
            checksum=checksum,
        )

    # ------------------------------------------------------------------ helpers
    def _blocking_ambiguous_mentions(
        self,
        segmentation: SegmentationResult,
        decision: DisambiguationDecision,
        itinerary: StructuredItinerary,
    ) -> tuple[str, ...]:
        """Return cross-city homonym mentions that actually bind a booking endpoint.

        Margin-based ``MentionResolution.ambiguous`` alone is insufficient because a
        popularity-skewed candidate can clear the margin threshold while still being
        a cross-city homonym; the candidate city set is the authoritative signal.
        Only mentions that resolve into the flight endpoints or the lodging anchor
        block ordering — an incidental homonym that does not bind a slot is ignored.
        """
        bound_ids: set[str] = set()
        for ep in (itinerary.origin, itinerary.destination, itinerary.lodging.stay_anchor):
            if ep is not None:
                bound_ids.add(ep.canonical_id)

        tok_by_idx = {tok.token_index: tok for tok in segmentation.tokens}
        surfaces: list[str] = []
        for res in decision.resolutions:
            cities = {cand.city_code for cand in res.candidates if cand.city_code}
            if len(cities) < 2:
                continue
            selected_id = res.selected.canonical_id if res.selected else ""
            binds_endpoint = selected_id in bound_ids
            first_idx = res.token_indices[0]
            prev = tok_by_idx.get(first_idx - 1)
            prev2 = tok_by_idx.get(first_idx - 2)
            nxt = tok_by_idx.get(res.token_indices[-1] + 1)
            window = {t.normalized.lower() for t in (prev2, prev, nxt) if t is not None}
            binds_lodging = bool(window & STAY_BINDING_CUES)
            if binds_endpoint or binds_lodging:
                surfaces.append(res.mention_text)
        return tuple(dict.fromkeys(surfaces))

    def _flight_city(self, itinerary: StructuredItinerary) -> str | None:
        dest = itinerary.destination
        if dest is not None and dest.entity_type in ("airport", "rail_station", "city"):
            return dest.city_code
        return None

    def _collect_flight_evidence(
        self,
        segmentation: SegmentationResult,
        itinerary: StructuredItinerary,
    ) -> tuple[str | None, list[ArbitrationEvidence]]:
        evidence: list[ArbitrationEvidence] = []
        dest = itinerary.destination
        flight_city: str | None = None
        if dest is not None and dest.entity_type in ("airport", "rail_station", "city"):
            flight_city = dest.city_code
            if dest.entity_type == "rail_station":
                code = EVIDENCE_RAIL_ARRIVAL
                desc = f"铁路到达站 {dest.canonical_name}（{dest.city_code}）构成可确认抵达依据"
            else:
                code = EVIDENCE_FLIGHT_DESTINATION
                desc = f"机票目的地 {dest.canonical_name} 落点城市 {dest.city_code}"
            evidence.append(
                ArbitrationEvidence(
                    code=code,
                    strength=0.9,
                    description=desc,
                    city_code=dest.city_code,
                    canonical_id=dest.canonical_id,
                )
            )
        if itinerary.flight_numbers:
            evidence.append(
                ArbitrationEvidence(
                    code=EVIDENCE_FLIGHT_NUMBER,
                    strength=0.85,
                    description=f"明确航班号 {list(itinerary.flight_numbers)} 强化机票落点可信度",
                    city_code=flight_city,
                    surface=" ".join(itinerary.flight_numbers),
                )
            )
        return flight_city, evidence

    def _collect_hotel_evidence(
        self,
        segmentation: SegmentationResult,
        decision: DisambiguationDecision,
        itinerary: StructuredItinerary,
        raw_text: str,
    ) -> tuple[bool, str | None, list[ArbitrationEvidence]]:
        """Return (explicit_stay_binding, hotel_city, evidence)."""
        evidence: list[ArbitrationEvidence] = []
        token_words = {tok.normalized.lower() for tok in segmentation.tokens}
        stay_resolutions = self._stay_bound_resolutions(segmentation, decision)
        stay_binding = bool(stay_resolutions) or bool(token_words & STAY_BINDING_CUES)

        anchor = itinerary.lodging.stay_anchor
        hotel_city = anchor.city_code if anchor is not None else None

        if anchor is None:
            return stay_binding, None, evidence

        # Distinguish an explicitly stay-bound anchor from the M5 destination
        # fallback (M5 defaults the stay anchor to the flight destination when
        # no independent lodging landmark is present).
        explicit_anchor_ids = {res.selected.canonical_id for res in stay_resolutions if res.selected}
        is_fallback = (
            anchor.canonical_id not in explicit_anchor_ids
            and itinerary.destination is not None
            and anchor.canonical_id == itinerary.destination.canonical_id
        )

        if is_fallback:
            evidence.append(
                ArbitrationEvidence(
                    code=EVIDENCE_STAY_ANCHOR_FALLBACK,
                    strength=0.2,
                    description=(
                        f"住宿锚点 {anchor.canonical_name} 由机票目的地回退生成，"
                        "未出现独立住宿指向，不构成停留依据"
                    ),
                    city_code=anchor.city_code,
                    canonical_id=anchor.canonical_id,
                )
            )
        else:
            evidence.append(
                ArbitrationEvidence(
                    code=EVIDENCE_EXPLICIT_STAY_ANCHOR,
                    strength=0.8,
                    description=f"住宿语境显式锚定 {anchor.canonical_name}（{anchor.city_code}）",
                    city_code=anchor.city_code,
                    canonical_id=anchor.canonical_id,
                )
            )

        if self._has_raw_cue(raw_text, token_words, GROUND_TRANSFER_CUES):
            cue = sorted(token_words & GROUND_TRANSFER_CUES) or self._matched_raw_cues(
                raw_text, GROUND_TRANSFER_CUES
            )
            evidence.append(
                ArbitrationEvidence(
                    code=EVIDENCE_GROUND_TRANSFER_LEG,
                    strength=0.75,
                    description=f"出现地面接驳/换乘词 {cue}，支持落地后前往酒店城市的独立行程段",
                    city_code=anchor.city_code,
                )
            )

        if itinerary.dates.nights is not None and itinerary.dates.nights > 0:
            evidence.append(
                ArbitrationEvidence(
                    code=EVIDENCE_MULTI_NIGHT_STAY,
                    strength=0.7,
                    description=f"明确住晚数 {itinerary.dates.nights} 晚，构成酒店城市的停留事实",
                    city_code=anchor.city_code,
                )
            )

        # A separately named city inside an explicit hotel-booking phrase corroborates
        # the hotel city even without a stay preposition directly attached.
        if self._has_raw_cue(raw_text, token_words, HOTEL_BOOKING_CUES):
            named_city = self._named_city_in_hotel_phrase(segmentation, decision, anchor)
            if named_city is not None:
                evidence.append(named_city)

        return stay_binding, hotel_city, evidence

    @staticmethod
    def _matched_raw_cues(raw_text: str, cues: frozenset[str]) -> list[str]:
        """Find cue phrases surviving inside raw text even when the tokenizer splits them."""
        lowered = raw_text.lower()
        return sorted(cue for cue in cues if cue.lower() in lowered)

    @classmethod
    def _has_raw_cue(
        cls,
        raw_text: str,
        token_words: set[str],
        cues: frozenset[str],
    ) -> bool:
        return bool(token_words & cues) or bool(cls._matched_raw_cues(raw_text, cues))

    def _stay_bound_resolutions(
        self,
        segmentation: SegmentationResult,
        decision: DisambiguationDecision,
    ) -> tuple[MentionResolution, ...]:
        """Find landmark/city mentions directly governed by a lodging cue token."""
        tok_by_idx = {tok.token_index: tok for tok in segmentation.tokens}
        bound: list[MentionResolution] = []
        for res in decision.resolutions:
            if res.selected is None:
                continue
            first_idx = res.token_indices[0]
            prev = tok_by_idx.get(first_idx - 1)
            prev2 = tok_by_idx.get(first_idx - 2)
            nxt_idx = res.token_indices[-1] + 1
            nxt = tok_by_idx.get(nxt_idx)
            window = [t.normalized.lower() for t in (prev2, prev, nxt) if t is not None]
            if any(word in STAY_BINDING_CUES for word in window):
                bound.append(res)
        return tuple(bound)

    def _named_city_in_hotel_phrase(
        self,
        segmentation: SegmentationResult,
        decision: DisambiguationDecision,
        anchor: object,
    ) -> ArbitrationEvidence | None:
        _ = segmentation
        for res in decision.resolutions:
            if res.selected is None:
                continue
            if res.selected.entity_type != "city":
                continue
            if res.selected.city_code != getattr(anchor, "city_code", None):
                continue
            return ArbitrationEvidence(
                code=EVIDENCE_HOTEL_NAMED_CITY,
                strength=0.7,
                description=f"酒店预订短语中显式命名城市 {res.selected.city_name}（{res.selected.city_code}）",
                city_code=res.selected.city_code,
                canonical_id=res.selected.canonical_id,
                surface=res.mention_text,
            )
        return None

    def _build(
        self,
        verdict: str,
        bookable: bool,
        flight_city: str | None,
        hotel_city: str | None,
        anchor_city: str | None,
        evidence: tuple[ArbitrationEvidence, ...],
        directive: HotelFilterDirective,
        rationale: str,
        ambiguous: tuple[str, ...],
        batch_id: str,
        checksum: str,
    ) -> CrossCityArbitration:
        return CrossCityArbitration(
            verdict=verdict,
            bookable=bookable,
            flight_city=flight_city,
            hotel_city=hotel_city,
            anchor_city=anchor_city,
            evidence=evidence,
            hotel_directive=directive,
            rationale=rationale,
            ambiguous_mentions=ambiguous,
            batch_id=batch_id,
            lexicon_checksum=checksum,
        )
