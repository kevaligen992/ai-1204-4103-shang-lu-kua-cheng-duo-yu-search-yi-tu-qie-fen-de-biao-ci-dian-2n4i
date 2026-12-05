"""Public data contracts for travel typo rectification and beam search guards."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from travel_intent_parser.multilang_segmenter.contracts import CharSpan


@dataclass(frozen=True)
class BeamGuardConfig:
    """Bounds governing candidate edit distance, length ratio, and repetition guard."""

    max_edit_distance: float = 2.1
    beam_width: int = 6
    max_length_ratio: float = 1.65
    min_length_ratio: float = 0.45
    repetition_penalty: float = 1.85
    max_repeat_ngram: int = 2
    max_token_expansion: int = 2

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> BeamGuardConfig:
        if not raw:
            return cls()
        return cls(
            max_edit_distance=float(raw.get("max_edit_distance", 2.1)),
            beam_width=int(raw.get("beam_width", 6)),
            max_length_ratio=float(raw.get("max_length_ratio", 1.65)),
            min_length_ratio=float(raw.get("min_length_ratio", 0.45)),
            repetition_penalty=float(raw.get("repetition_penalty", 1.85)),
            max_repeat_ngram=int(raw.get("max_repeat_ngram", 2)),
            max_token_expansion=int(raw.get("max_token_expansion", 2)),
        )


@dataclass(frozen=True)
class SpellCandidate:
    """Single candidate replacement scored by phonetic and edit-distance cost."""

    candidate_text: str
    edit_cost: float
    phonetic_match: bool
    length_ratio: float
    guard_rejected: bool = False
    guard_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_text": self.candidate_text,
            "edit_cost": round(self.edit_cost, 4),
            "phonetic_match": self.phonetic_match,
            "length_ratio": round(self.length_ratio, 4),
            "guard_rejected": self.guard_rejected,
            "guard_reason": self.guard_reason,
        }


@dataclass(frozen=True)
class TokenCorrection:
    """Per-token spell rectification decision retaining original raw character span."""

    token_index: int
    original_surface: str
    original_normalized: str
    rectified_text: str
    span: CharSpan
    was_corrected: bool
    edit_cost: float
    phonetic_hit: bool
    repetition_suppressed: bool = False
    alternatives: tuple[SpellCandidate, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "token_index": self.token_index,
            "original_surface": self.original_surface,
            "original_normalized": self.original_normalized,
            "rectified_text": self.rectified_text,
            "span": self.span.to_dict(),
            "was_corrected": self.was_corrected,
            "edit_cost": round(self.edit_cost, 4),
            "phonetic_hit": self.phonetic_hit,
            "repetition_suppressed": self.repetition_suppressed,
            "alternatives": [alt.to_dict() for alt in self.alternatives],
        }


@dataclass(frozen=True)
class RectificationReport:
    """Sequence-level beam decoding output for an entire segmented travel query."""

    batch_id: str
    corrections: tuple[TokenCorrection, ...]
    rectified_tokens: tuple[str, ...]
    corrected_count: int
    repetition_guard_triggers: int
    length_guard_rejections: int
    beam_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "corrected_count": self.corrected_count,
            "repetition_guard_triggers": self.repetition_guard_triggers,
            "length_guard_rejections": self.length_guard_rejections,
            "beam_score": round(self.beam_score, 4),
            "rectified_tokens": list(self.rectified_tokens),
            "corrections": [item.to_dict() for item in self.corrections],
        }
