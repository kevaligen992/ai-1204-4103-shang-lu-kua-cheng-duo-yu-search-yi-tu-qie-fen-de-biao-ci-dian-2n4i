"""Mixed-script travel query tokenizer preserving exact raw character offsets (TRAP-45)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from travel_intent_parser.multilang_segmenter.contracts import (
    CharSpan,
    ScriptCategory,
    SegmentToken,
)

INVISIBLE_CHARS = frozenset({"\u200b", "\u200c", "\u200d", "\ufeff", "\u2060", "\u00ad"})
VARIATION_SELECTORS = frozenset({"\ufe0e", "\ufe0f"})

# Structured travel compound patterns matched on NFKC-projected normalized buffer
COMPOUND_PATTERNS: tuple[tuple[ScriptCategory, re.Pattern[str]], ...] = (
    (ScriptCategory.DATE_EXPR, re.compile(r"\b20\d{2}[-/.](?:0?[1-9]|1[0-2])[-/.](?:0?[1-9]|[12]\d|3[01])\b")),
    (ScriptCategory.DATE_EXPR, re.compile(r"(?:0?[1-9]|1[0-2])月(?:0?[1-9]|[12]\d|3[01])[日号]")),
    (ScriptCategory.CURRENCY_EXPR, re.compile(r"(?:\$|¥|￥)\s*\d{2,6}(?:\.\d{1,2})?")),
    (ScriptCategory.CURRENCY_EXPR, re.compile(r"\d{2,6}(?:\.\d{1,2})?\s*(?:元|块|rmb|cny|usd|jpy|sgd)\b", re.I)),
    (ScriptCategory.STAR_EXPR, re.compile(r"(?:[1-5一二三四五]-?\s*(?:星级?|star)|(?:three|four|five)-?star)\b", re.I)),
    (ScriptCategory.FLIGHT_NO, re.compile(r"\b(?:CA|MU|CZ|HO|FM|NH|JL|SQ|UA|AA|DL|CX)\d{3,4}\b", re.I)),
)

# Domain morphemes prioritized during greedy CJK/Kana segmentation
CJK_DOMAIN_TERMS: tuple[str, ...] = tuple(
    sorted(
        {
            "上海虹桥", "虹桥机场", "虹桥火车站", "虹桥高铁站", "虹桥枢纽", "虹桥站", "虹桥",
            "上海浦东", "浦东机场", "浦东", "北京首都", "首都机场", "北京大兴", "大兴机场",
            "东京羽田", "羽田机场", "羽田空港", "羽田国际", "羽田", "东京成田", "成田机场", "成田空港", "成田",
            "大阪关西", "关西机场", "関西空港", "新大阪駅", "新大阪站", "新大阪", "大阪",
            "成都天府", "天府机场", "成都", "新加坡", "樟宜机场", "樟宜", "宝安机场", "深圳", "上海", "北京", "东京",
            "上海中山公园", "北京中山公园", "深圳中山公园", "长宁中山公园", "南山中山公园", "中山公园",
            "北京朝阳", "辽宁朝阳", "朝阳", "新宿西口", "新宿站", "新宿", "圣何塞", "硅谷机场",
            "商务酒店", "五星酒店", "四星酒店", "三星酒店", "酒店", "机票", "高铁", "火车", "航班",
            "五星", "四星", "三星", "附近", "预算", "以内", "不超过", "封顶", "差标",
            "から", "まで", "ホテル", "シンジュク", "ハネダ", "ナリタ", "プドン", "ホンチャオ", "カンサイ",
            "从", "到", "飞", "去", "往", "至", "住", "晚", "天", "沪",
        },
        key=len,
        reverse=True,
    )
)

TRAVEL_CUE_WORDS = frozenset(
    {
        "from", "to", "fly", "flight", "hotel", "stay", "night", "nights", "cap", "budget",
        "airport", "station", "rail", "star", "nearby", "business",
        "从", "到", "飞", "去", "往", "至", "住", "酒店", "机票", "航班", "高铁", "火车",
        "预算", "以内", "差标", "封顶", "附近", "五星", "四星", "三星", "晚",
        "から", "まで", "ホテル", "空港", "駅",
    }
)

PINYIN_HINT_FRAGMENTS = frozenset(
    {
        "hongqiao", "hongqio", "pudong", "pudongg", "shanghai", "beijing", "shoudu",
        "daxing", "chaoyang", "zhongshan", "shenzhen", "tianfu", "chengdu", "haneda",
        "hanedaa", "narita", "shinjuku", "kansai", "osaka", "changi", "singapore",
    }
)


@dataclass(frozen=True)
class ProjectedBuffer:
    """NFKC-normalized text paired with exact source [orig_start, orig_end) index map."""

    norm_text: str
    orig_starts: tuple[int, ...]
    orig_ends: tuple[int, ...]
    fullwidth_flags: tuple[bool, ...]
    dropped_invisible_count: int


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF


def _is_kana(ch: str) -> bool:
    code = ord(ch)
    return 0x3040 <= code <= 0x30FF or 0x31F0 <= code <= 0x31FF


def _is_emoji_char(ch: str) -> bool:
    code = ord(ch)
    if code in (0x2708, 0x2709, 0x2764, 0x2600, 0x2601, 0x260E, 0x2615):
        return True
    if 0x1F300 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF:
        return True
    return unicodedata.category(ch) == "So"


def project_with_exact_offsets(raw_text: str) -> ProjectedBuffer:
    """Normalize character-by-character via NFKC while keeping exact original indices (TRAP-45)."""
    norm_chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    fw_flags: list[bool] = []
    dropped_invisible = 0

    idx = 0
    total = len(raw_text)
    while idx < total:
        ch = raw_text[idx]
        if ch in INVISIBLE_CHARS:
            dropped_invisible += 1
            idx += 1
            continue
        # Combine emoji base character with an immediately following variation selector
        step_end = idx + 1
        if step_end < total and raw_text[step_end] in VARIATION_SELECTORS:
            step_end += 1
        chunk = raw_text[idx:step_end]
        if _is_emoji_char(ch):
            norm_chars.append(ch)
            starts.append(idx)
            ends.append(step_end)
            fw_flags.append(False)
            idx = step_end
            continue

        mapped = unicodedata.normalize("NFKC", chunk)
        is_fw = unicodedata.east_asian_width(ch) == "F" or (mapped != chunk)
        if not mapped:
            dropped_invisible += 1
            idx = step_end
            continue
        for m_ch in mapped:
            norm_chars.append(m_ch)
            starts.append(idx)
            ends.append(step_end)
            fw_flags.append(is_fw)
        idx = step_end

    return ProjectedBuffer(
        norm_text="".join(norm_chars),
        orig_starts=tuple(starts),
        orig_ends=tuple(ends),
        fullwidth_flags=tuple(fw_flags),
        dropped_invisible_count=dropped_invisible,
    )


def _match_compounds(norm_text: str) -> list[tuple[int, int, ScriptCategory]]:
    """Find non-overlapping structured travel compound spans on normalized text."""
    candidates: list[tuple[int, int, ScriptCategory]] = []
    for category, pattern in COMPOUND_PATTERNS:
        for match in pattern.finditer(norm_text):
            candidates.append((match.start(), match.end(), category))
    candidates.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    selected: list[tuple[int, int, ScriptCategory]] = []
    cursor = 0
    for start, end, category in candidates:
        if start >= cursor:
            selected.append((start, end, category))
            cursor = end
    return selected


def _segment_cjk_or_kana_run(
    norm_text: str,
    run_start: int,
    run_end: int,
    extra_terms: tuple[str, ...],
) -> list[tuple[int, int, ScriptCategory]]:
    """Greedy longest-match segmentation over a CJK or Kana run."""
    terms = extra_terms + CJK_DOMAIN_TERMS if extra_terms else CJK_DOMAIN_TERMS
    pieces: list[tuple[int, int, ScriptCategory]] = []
    pos = run_start
    while pos < run_end:
        matched_len = 0
        for term in terms:
            tlen = len(term)
            if tlen <= run_end - pos and norm_text[pos : pos + tlen] == term:
                matched_len = tlen
                break
        if matched_len > 0:
            sub = norm_text[pos : pos + matched_len]
            cat = ScriptCategory.KANA if all(_is_kana(c) for c in sub) else ScriptCategory.CJK
            pieces.append((pos, pos + matched_len, cat))
            pos += matched_len
            continue

        # Fallback: group contiguous Kana or 2-char CJK chunk until next known term boundary
        ch = norm_text[pos]
        if _is_kana(ch):
            end = pos + 1
            while end < run_end and _is_kana(norm_text[end]):
                end += 1
            pieces.append((pos, end, ScriptCategory.KANA))
            pos = end
        else:
            end = pos + 1
            while end < run_end and _is_cjk(norm_text[end]) and (end - pos) < 4:
                if any(norm_text.startswith(t, end) for t in terms if len(t) >= 1 and len(t) <= run_end - end):
                    break
                end += 1
            pieces.append((pos, end, ScriptCategory.CJK))
            pos = end
    return pieces


def _classify_latin_token(text: str) -> ScriptCategory:
    """Differentiate IATA 3-letter codes, Pinyin travel forms, and general Latin tokens."""
    stripped = text.strip()
    if len(stripped) == 3 and stripped.isalpha() and stripped.isupper():
        return ScriptCategory.IATA_CODE
    low = stripped.lower()
    if low in PINYIN_HINT_FRAGMENTS:
        return ScriptCategory.PINYIN
    return ScriptCategory.LATIN


def tokenize_multilang(
    raw_text: str,
    extra_terms: tuple[str, ...] = (),
) -> tuple[list[SegmentToken], int]:
    """Tokenize mixed CN/EN/JP/Pinyin query while preserving exact raw character offsets (TRAP-45)."""
    projected = project_with_exact_offsets(raw_text)
    norm_text = projected.norm_text
    compounds = _match_compounds(norm_text)

    raw_spans: list[tuple[int, int, ScriptCategory]] = []
    comp_idx = 0
    pos = 0
    total = len(norm_text)

    while pos < total:
        if comp_idx < len(compounds) and pos == compounds[comp_idx][0]:
            c_start, c_end, c_cat = compounds[comp_idx]
            raw_spans.append((c_start, c_end, c_cat))
            pos = c_end
            comp_idx += 1
            continue

        next_comp = compounds[comp_idx][0] if comp_idx < len(compounds) else total
        ch = norm_text[pos]
        if ch.isspace():
            pos += 1
            continue
        if _is_emoji_char(ch):
            raw_spans.append((pos, pos + 1, ScriptCategory.EMOJI))
            pos += 1
            continue
        if _is_cjk(ch) or _is_kana(ch):
            end = pos + 1
            while end < next_comp and (_is_cjk(norm_text[end]) or _is_kana(norm_text[end])):
                end += 1
            raw_spans.extend(_segment_cjk_or_kana_run(norm_text, pos, end, extra_terms))
            pos = end
            continue
        if ch.isascii() and ch.isalpha():
            end = pos + 1
            while end < next_comp and (
                (norm_text[end].isascii() and norm_text[end].isalnum()) or norm_text[end] in ("-", "'")
            ):
                end += 1
            piece = norm_text[pos:end].strip("-")
            if piece:
                actual_end = pos + len(piece)
                raw_spans.append((pos, actual_end, _classify_latin_token(piece)))
            pos = end
            continue
        if ch.isdigit():
            end = pos + 1
            while end < next_comp and (norm_text[end].isdigit() or norm_text[end] == "."):
                end += 1
            raw_spans.append((pos, end, ScriptCategory.NUMBER))
            pos = end
            continue
        raw_spans.append((pos, pos + 1, ScriptCategory.PUNCT))
        pos += 1

    tokens: list[SegmentToken] = []
    for idx, (n_start, n_end, category) in enumerate(raw_spans):
        orig_start = projected.orig_starts[n_start]
        orig_end = projected.orig_ends[n_end - 1]
        surface = raw_text[orig_start:orig_end]
        normalized = norm_text[n_start:n_end].lower()
        fw_mapped = any(projected.fullwidth_flags[n_start:n_end])
        is_cue = normalized in TRAVEL_CUE_WORDS or category in (
            ScriptCategory.DATE_EXPR,
            ScriptCategory.CURRENCY_EXPR,
            ScriptCategory.STAR_EXPR,
            ScriptCategory.FLIGHT_NO,
        )
        tokens.append(
            SegmentToken(
                token_index=idx,
                surface=surface,
                normalized=normalized,
                category=category,
                span=CharSpan(start=orig_start, end=orig_end),
                is_fullwidth_mapped=fw_mapped,
                is_travel_cue=is_cue,
            )
        )
    return tokens, projected.dropped_invisible_count


def verify_span_fidelity(raw_text: str, tokens: list[SegmentToken]) -> bool:
    """Verify every token span slices back to its exact untouched raw_text surface."""
    last_end = 0
    for tok in tokens:
        if tok.span.start < last_end or tok.span.end > len(raw_text) or tok.span.start >= tok.span.end:
            return False
        if raw_text[tok.span.start : tok.span.end] != tok.surface:
            return False
        last_end = tok.span.end
    return True
