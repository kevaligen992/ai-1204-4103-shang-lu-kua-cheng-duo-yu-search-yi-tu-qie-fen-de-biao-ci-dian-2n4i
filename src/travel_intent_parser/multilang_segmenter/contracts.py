"""Public data contracts for multilingual travel query segmentation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ScriptCategory(str, Enum):
    """Script and semantic token classes produced by the travel segmenter."""

    CJK = "cjk"
    KANA = "kana"
    LATIN = "latin"
    PINYIN = "pinyin"
    IATA_CODE = "iata_code"
    DATE_EXPR = "date_expr"
    CURRENCY_EXPR = "currency_expr"
    STAR_EXPR = "star_expr"
    FLIGHT_NO = "flight_no"
    NUMBER = "number"
    EMOJI = "emoji"
    PUNCT = "punct"


@dataclass(frozen=True)
class CharSpan:
    """Half-open character offset span [start, end) into the untouched raw query."""

    start: int
    end: int

    def length(self) -> int:
        return max(0, self.end - self.start)

    def to_dict(self) -> dict[str, int]:
        return {"start": self.start, "end": self.end}


@dataclass(frozen=True)
class RawQueryEnvelope:
    """Incoming multilingual corporate travel search request envelope."""

    raw_text: str
    locale: str = "zh-CN"
    policy_profile: str = "corp_standard_2026"
    query_id: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "query_id": self.query_id,
            "raw_text": self.raw_text,
            "locale": self.locale,
            "policy_profile": self.policy_profile,
        }


@dataclass(frozen=True)
class SegmentToken:
    """Single token carrying both untouched original surface and normalized form."""

    token_index: int
    surface: str
    normalized: str
    category: ScriptCategory
    span: CharSpan
    is_fullwidth_mapped: bool = False
    is_travel_cue: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "token_index": self.token_index,
            "surface": self.surface,
            "normalized": self.normalized,
            "category": self.category.value,
            "span": self.span.to_dict(),
            "is_fullwidth_mapped": self.is_fullwidth_mapped,
            "is_travel_cue": self.is_travel_cue,
        }


@dataclass(frozen=True)
class SegmentationResult:
    """Offset-verified token stream and script summary for a travel query."""

    raw_text: str
    locale: str
    tokens: tuple[SegmentToken, ...]
    script_counts: dict[str, int] = field(default_factory=dict)
    dropped_invisible_count: int = 0
    offset_verified: bool = True

    def content_tokens(self) -> list[SegmentToken]:
        """Return tokens excluding emoji and punctuation markers."""
        return [
            tok
            for tok in self.tokens
            if tok.category not in (ScriptCategory.EMOJI, ScriptCategory.PUNCT)
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_text": self.raw_text,
            "locale": self.locale,
            "token_count": len(self.tokens),
            "script_counts": dict(self.script_counts),
            "dropped_invisible_count": self.dropped_invisible_count,
            "offset_verified": self.offset_verified,
            "tokens": [tok.to_dict() for tok in self.tokens],
        }
