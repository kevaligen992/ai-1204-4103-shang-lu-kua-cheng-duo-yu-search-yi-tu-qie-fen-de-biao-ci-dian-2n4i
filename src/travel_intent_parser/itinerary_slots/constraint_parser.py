"""Structured itinerary slot extraction and corporate travel policy validation."""

from __future__ import annotations

import datetime as _dt
import re
from typing import Sequence

from travel_intent_parser.itinerary_slots.contracts import (
    BudgetCapSlot,
    DateWindowSlot,
    LegEndpoint,
    LodgingPreferenceSlot,
    PolicyCapConfig,
    SlotValidationIssue,
    StructuredItinerary,
)
from travel_intent_parser.landmark_disambiguator.contracts import (
    DisambiguationDecision,
    MentionResolution,
)
from travel_intent_parser.multilang_segmenter.contracts import (
    ScriptCategory,
    SegmentationResult,
    SegmentToken,
)

ORIGIN_PREPOSITIONS = frozenset({"从", "from", "出发"})
ORIGIN_POSTPOSITIONS = frozenset({"から"})
DEST_PREPOSITIONS = frozenset({"到", "飞", "去", "往", "至", "to", "->"})
DEST_POSTPOSITIONS = frozenset({"まで"})
STAY_PREPOSITIONS = frozenset({"住", "附近", "stay", "hotel", "酒店", "商务酒店", "ホテル"})

CURRENCY_TO_CNY: dict[str, float] = {
    "CNY": 1.0,
    "RMB": 1.0,
    "元": 1.0,
    "块": 1.0,
    "¥": 1.0,
    "￥": 1.0,
    "USD": 7.2,
    "$": 7.2,
    "JPY": 0.048,
    "SGD": 5.35,
}

STAR_WORD_MAP: dict[str, int] = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "three": 3, "four": 4, "five": 5,
}

ISO_DATE_RE = re.compile(r"^(20\d{2})[-/.](0?[1-9]|1[0-2])[-/.](0?[1-9]|[12]\d|3[01])$")
CN_DATE_RE = re.compile(r"^(0?[1-9]|1[0-2])月(0?[1-9]|[12]\d|3[01])[日号]$")
CURRENCY_RE = re.compile(r"(?:(\$|¥|￥)\s*(\d{2,6}(?:\.\d{1,2})?)|(\d{2,6}(?:\.\d{1,2})?)\s*(元|块|rmb|cny|usd|jpy|sgd))", re.I)
NIGHTS_RE = re.compile(r"(?:住?\s*(\d{1,2})\s*(?:晚|夜)|(\d{1,2})\s*nights?)", re.I)


def _to_endpoint(res: MentionResolution) -> LegEndpoint | None:
    if res.selected is None:
        return None
    sel = res.selected
    return LegEndpoint(
        canonical_id=sel.canonical_id,
        canonical_name=sel.canonical_name,
        city_code=sel.city_code,
        country_code=sel.country_code,
        entity_type=sel.entity_type,
        iata_code=sel.iata_code,
        confidence=res.top_confidence,
    )


def parse_date_window(tokens: Sequence[SegmentToken], raw_text: str, reference_date: str) -> DateWindowSlot:
    """Extract departure/return dates and stay night counts from normalized tokens."""
    ref_year = int(reference_date[:4])
    parsed_dates: list[str] = []

    for tok in tokens:
        if tok.category != ScriptCategory.DATE_EXPR:
            continue
        m_iso = ISO_DATE_RE.match(tok.normalized)
        if m_iso:
            y, mo, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
            try:
                parsed_dates.append(_dt.date(y, mo, d).isoformat())
            except ValueError:
                continue
            continue
        m_cn = CN_DATE_RE.match(tok.normalized)
        if m_cn:
            mo, d = int(m_cn.group(1)), int(m_cn.group(2))
            try:
                parsed_dates.append(_dt.date(ref_year, mo, d).isoformat())
            except ValueError:
                continue

    nights: int | None = None
    m_nights = NIGHTS_RE.search(raw_text)
    if m_nights:
        raw_n = m_nights.group(1) or m_nights.group(2)
        if raw_n:
            nights = int(raw_n)

    depart = parsed_dates[0] if parsed_dates else None
    ret = parsed_dates[1] if len(parsed_dates) >= 2 else None
    if depart and not ret and nights is not None and nights > 0:
        d_obj = _dt.date.fromisoformat(depart)
        ret = (d_obj + _dt.timedelta(days=nights)).isoformat()
    elif depart and ret and nights is None:
        delta = (_dt.date.fromisoformat(ret) - _dt.date.fromisoformat(depart)).days
        if delta > 0:
            nights = delta

    return DateWindowSlot(depart_date=depart, return_date=ret, nights=nights)


def parse_star_rating(tokens: Sequence[SegmentToken], raw_text: str) -> int | None:
    """Parse requested hotel star rating from CN or EN star tokens."""
    for tok in tokens:
        if tok.category == ScriptCategory.STAR_EXPR or "星" in tok.normalized or "star" in tok.normalized:
            m_digit = re.search(r"([1-5])", tok.normalized)
            if m_digit:
                return int(m_digit.group(1))
            for word, val in STAR_WORD_MAP.items():
                if word in tok.normalized:
                    return val
    m_raw = re.search(r"([一二三四五1-5])星", raw_text)
    if m_raw:
        sym = m_raw.group(1)
        return int(sym) if sym.isdigit() else STAR_WORD_MAP.get(sym)
    return None


def parse_budget_cap(
    tokens: Sequence[SegmentToken],
    destination: LegEndpoint | None,
    stay_anchor: LegEndpoint | None,
    policy_profile: str,
    policy_config: PolicyCapConfig,
) -> BudgetCapSlot:
    """Extract user lodging budget cap, convert to CNY, and compare against city-tier policy cap."""
    requested_amount: float | None = None
    currency = "CNY"
    normalized_cny: float | None = None

    for tok in tokens:
        if tok.category != ScriptCategory.CURRENCY_EXPR:
            continue
        match = CURRENCY_RE.search(tok.normalized)
        if not match:
            continue
        if match.group(1) and match.group(2):
            sym, amt_str = match.group(1), match.group(2)
        else:
            amt_str, sym = match.group(3), match.group(4)
        requested_amount = float(amt_str)
        norm_sym = sym.upper()
        currency = "CNY" if norm_sym in ("元", "块", "RMB", "¥", "￥") else ("USD" if norm_sym == "$" else norm_sym)
        rate = CURRENCY_TO_CNY.get(norm_sym, CURRENCY_TO_CNY.get(currency, 1.0))
        normalized_cny = round(requested_amount * rate, 2)
        break

    ref_endpoint = stay_anchor or destination
    policy_cap = policy_config.default_hotel_cny
    if ref_endpoint is not None:
        if ref_endpoint.city_code in policy_config.intl_cities or ref_endpoint.country_code != "CN":
            policy_cap = policy_config.intl_hotel_cny
        elif ref_endpoint.city_code in policy_config.tier1_cities:
            policy_cap = policy_config.tier1_hotel_cny
        else:
            policy_cap = policy_config.tier2_hotel_cny

    if "exec" in policy_profile.lower():
        policy_cap = round(policy_cap * 1.35, 2)

    within = True if normalized_cny is None else (normalized_cny <= policy_cap)
    return BudgetCapSlot(
        requested_amount=requested_amount,
        currency=currency,
        normalized_cny=normalized_cny,
        policy_cap_cny=policy_cap,
        within_policy=within,
    )


def assign_route_endpoints(
    segmentation: SegmentationResult,
    decision: DisambiguationDecision,
) -> tuple[LegEndpoint | None, LegEndpoint | None, LegEndpoint | None]:
    """Assign disambiguated landmarks to origin, destination, and stay anchor slots."""
    if decision.ood_rejected or not decision.resolutions:
        return None, None, None

    tok_by_idx = {tok.token_index: tok for tok in segmentation.tokens}
    origin: LegEndpoint | None = None
    destination: LegEndpoint | None = None
    stay_anchor: LegEndpoint | None = None
    unassigned: list[LegEndpoint] = []

    for res in decision.resolutions:
        ep = _to_endpoint(res)
        if ep is None:
            continue
        first_idx = res.token_indices[0]
        last_idx = res.token_indices[-1]
        prev_tok = tok_by_idx.get(first_idx - 1)
        prev2_tok = tok_by_idx.get(first_idx - 2)
        next_tok = tok_by_idx.get(last_idx + 1)

        prev_word = prev_tok.normalized if prev_tok else ""
        prev2_word = prev2_tok.normalized if prev2_tok else ""
        next_word = next_tok.normalized if next_tok else ""

        if prev_word in ORIGIN_PREPOSITIONS or next_word in ORIGIN_POSTPOSITIONS:
            if origin is None:
                origin = ep
                continue
        if prev_word in STAY_PREPOSITIONS or next_word in ("附近", "酒店", "商务酒店"):
            if stay_anchor is None and ep.entity_type in ("landmark", "city", "rail_station"):
                stay_anchor = ep
                continue
        if prev_word in DEST_PREPOSITIONS or prev2_word in DEST_PREPOSITIONS or next_word in DEST_POSTPOSITIONS:
            if destination is None:
                destination = ep
                continue
        unassigned.append(ep)

    for ep in unassigned:
        if origin is None and destination is None and stay_anchor is None:
            if ep.entity_type == "landmark":
                stay_anchor = ep
            else:
                origin = ep
        elif origin is None and ep.entity_type in ("airport", "rail_station", "city"):
            origin = ep
        elif destination is None:
            if origin is not None and ep.city_code == origin.city_code and ep.entity_type == "landmark":
                stay_anchor = stay_anchor or ep
            else:
                destination = ep
        elif stay_anchor is None:
            stay_anchor = ep

    # If only one endpoint was detected as origin in a hotel-only query, treat it as destination/stay
    if origin is not None and destination is None and stay_anchor is None:
        all_words = {tok.normalized for tok in segmentation.tokens}
        if all_words & STAY_PREPOSITIONS:
            stay_anchor = origin
            origin = None

    return origin, destination, stay_anchor


def validate_itinerary_constraints(
    origin: LegEndpoint | None,
    destination: LegEndpoint | None,
    dates: DateWindowSlot,
    lodging: LodgingPreferenceSlot,
    budget: BudgetCapSlot,
    ood_rejected: bool,
) -> list[SlotValidationIssue]:
    """Validate structural route consistency and corporate travel policy compliance."""
    issues: list[SlotValidationIssue] = []
    if ood_rejected:
        issues.append(
            SlotValidationIssue(
                code="OOD_QUERY_BLOCKED",
                severity="error",
                message="Query rejected by OOD gate; structured travel slots cannot be booked",
            )
        )
        return issues

    if origin and destination and origin.canonical_id == destination.canonical_id:
        issues.append(
            SlotValidationIssue(
                code="SAME_ORIGIN_DESTINATION",
                severity="error",
                message=f"Origin and destination resolved to identical endpoint {origin.canonical_id}",
            )
        )

    if dates.depart_date and dates.return_date:
        dep = _dt.date.fromisoformat(dates.depart_date)
        ret = _dt.date.fromisoformat(dates.return_date)
        if ret < dep:
            issues.append(
                SlotValidationIssue(
                    code="RETURN_BEFORE_DEPARTURE",
                    severity="error",
                    message=f"Return date {dates.return_date} precedes departure date {dates.depart_date}",
                )
            )

    if budget.normalized_cny is not None and budget.policy_cap_cny is not None and not budget.within_policy:
        issues.append(
            SlotValidationIssue(
                code="HOTEL_POLICY_CAP_EXCEEDED",
                severity="warning",
                message=(
                    f"Requested lodging cap {budget.normalized_cny:.0f} CNY exceeds "
                    f"corporate cap {budget.policy_cap_cny:.0f} CNY"
                ),
            )
        )

    if lodging.wants_hotel and lodging.star_rating is not None and lodging.star_rating >= 5:
        issues.append(
            SlotValidationIssue(
                code="FIVE_STAR_APPROVAL_REQUIRED",
                severity="warning",
                message="5-star hotel preference requires manager pre-approval under standard corporate policy",
            )
        )

    if origin is None and destination is None and lodging.stay_anchor is None:
        issues.append(
            SlotValidationIssue(
                code="NO_GEO_ENDPOINTS",
                severity="error",
                message="No usable departure, arrival, or lodging landmark extracted from query",
            )
        )
    return issues


def assemble_structured_itinerary(
    segmentation: SegmentationResult,
    decision: DisambiguationDecision,
    policy_profile: str,
    policy_config: PolicyCapConfig,
) -> StructuredItinerary:
    """Run full slot extraction and constraint validation into a StructuredItinerary."""
    origin, destination, stay_anchor = assign_route_endpoints(segmentation, decision)
    dates = parse_date_window(segmentation.tokens, segmentation.raw_text, policy_config.reference_date)
    star_rating = parse_star_rating(segmentation.tokens, segmentation.raw_text)
    token_words = {tok.normalized for tok in segmentation.tokens}

    wants_hotel = bool(
        (token_words & STAY_PREPOSITIONS)
        or star_rating is not None
        or stay_anchor is not None
        or (dates.nights is not None and dates.nights > 0)
    )
    lodging = LodgingPreferenceSlot(
        wants_hotel=wants_hotel,
        star_rating=star_rating,
        stay_anchor=stay_anchor or (destination if wants_hotel else None),
    )
    budget = parse_budget_cap(
        tokens=segmentation.tokens,
        destination=destination,
        stay_anchor=lodging.stay_anchor,
        policy_profile=policy_profile,
        policy_config=policy_config,
    )

    modes: list[str] = []
    if not decision.ood_rejected:
        has_air = (
            bool(token_words & {"飞", "机票", "航班", "fly", "flight", "airport", "空港"})
            or (origin is not None and origin.entity_type == "airport")
            or (destination is not None and destination.entity_type == "airport")
        )
        has_rail = (
            bool(token_words & {"高铁", "火车", "rail", "train", "駅"})
            or (origin is not None and origin.entity_type == "rail_station")
            or (destination is not None and destination.entity_type == "rail_station")
        )
        if has_air:
            modes.append("flight")
        if has_rail:
            modes.append("rail")
        if wants_hotel:
            modes.append("hotel")
        if not modes and (origin or destination or stay_anchor):
            modes.append("general_travel")

    flight_numbers = tuple(
        tok.normalized.upper()
        for tok in segmentation.tokens
        if tok.category == ScriptCategory.FLIGHT_NO
    )
    issues = validate_itinerary_constraints(
        origin=origin,
        destination=destination,
        dates=dates,
        lodging=lodging,
        budget=budget,
        ood_rejected=decision.ood_rejected,
    )
    has_error = any(item.severity == "error" for item in issues)
    return StructuredItinerary(
        intent_modes=tuple(modes),
        origin=origin,
        destination=destination,
        dates=dates,
        lodging=lodging,
        budget=budget,
        flight_numbers=flight_numbers,
        policy_profile=policy_profile,
        validation_issues=tuple(issues),
        valid=not has_error,
    )
