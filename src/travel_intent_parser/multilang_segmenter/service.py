"""Service facade for multilingual corporate travel query segmentation."""

from __future__ import annotations

from collections import Counter
from typing import Iterable

from travel_intent_parser.core.geo_vault import QueryValidationError
from travel_intent_parser.multilang_segmenter.contracts import (
    RawQueryEnvelope,
    ScriptCategory,
    SegmentationResult,
)
from travel_intent_parser.multilang_segmenter.script_tokenizer import (
    tokenize_multilang,
    verify_span_fidelity,
)


class MultilangSegmenterService:
    """Segments mixed CN/EN/JP/Pinyin queries with strict offset verification."""

    def __init__(self, extra_cjk_terms: Iterable[str] = ()) -> None:
        self._extra_terms: tuple[str, ...] = tuple(
            sorted({t.strip() for t in extra_cjk_terms if t and t.strip()}, key=len, reverse=True)
        )

    def register_cjk_terms(self, terms: Iterable[str]) -> int:
        """Merge additional CJK/Kana landmark aliases into the greedy segmenter."""
        merged = set(self._extra_terms)
        for item in terms:
            cleaned = item.strip()
            if len(cleaned) >= 2 and any(ord(ch) > 127 for ch in cleaned):
                merged.add(cleaned)
        self._extra_terms = tuple(sorted(merged, key=len, reverse=True))
        return len(self._extra_terms)

    def segment(self, envelope: RawQueryEnvelope) -> SegmentationResult:
        """Validate and segment a multilingual query envelope."""
        if not isinstance(envelope.raw_text, str) or not envelope.raw_text.strip():
            raise QueryValidationError("Travel search query must be a non-empty string")
        if len(envelope.raw_text) > 1024:
            raise QueryValidationError(
                "Travel search query exceeds 1024-character gateway limit",
                detail={"length": len(envelope.raw_text)},
            )

        tokens, dropped = tokenize_multilang(envelope.raw_text, extra_terms=self._extra_terms)
        verified = verify_span_fidelity(envelope.raw_text, tokens)
        if not verified:
            raise QueryValidationError(
                "Token offset fidelity check failed against original query string",
                detail={"raw_length": len(envelope.raw_text), "token_count": len(tokens)},
            )

        counts = Counter(tok.category.value for tok in tokens)
        return SegmentationResult(
            raw_text=envelope.raw_text,
            locale=envelope.locale,
            tokens=tuple(tokens),
            script_counts=dict(sorted(counts.items())),
            dropped_invisible_count=dropped,
            offset_verified=verified,
        )

    def segment_text(
        self,
        raw_text: str,
        locale: str = "zh-CN",
        policy_profile: str = "corp_standard_2026",
        query_id: str = "",
    ) -> SegmentationResult:
        """Convenience wrapper accepting a raw query string directly."""
        envelope = RawQueryEnvelope(
            raw_text=raw_text,
            locale=locale,
            policy_profile=policy_profile,
            query_id=query_id,
        )
        return self.segment(envelope)

    def travel_cue_ratio(self, result: SegmentationResult) -> float:
        """Compute fraction of content tokens carrying recognized travel signals."""
        content = [
            t
            for t in result.tokens
            if t.category not in (ScriptCategory.EMOJI, ScriptCategory.PUNCT)
        ]
        if not content:
            return 0.0
        cues = sum(1 for t in content if t.is_travel_cue)
        return round(cues / len(content), 4)
