"""Public data contracts for landmark disambiguation and OOD calibration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from travel_intent_parser.multilang_segmenter.contracts import CharSpan


@dataclass(frozen=True)
class CalibrationConfig:
    """Parameters for temperature scaling, context boosts, and OOD rejection."""

    temperature: float = 1.25
    ood_confidence_threshold: float = 0.48
    ood_energy_threshold: float = -0.35
    min_travel_signal_score: float = 0.30
    city_context_bonus: float = 2.4
    type_alignment_bonus: float = 1.35
    popularity_weight: float = 0.65

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> CalibrationConfig:
        if not raw:
            return cls()
        return cls(
            temperature=float(raw.get("temperature", 1.25)),
            ood_confidence_threshold=float(raw.get("ood_confidence_threshold", 0.48)),
            ood_energy_threshold=float(raw.get("ood_energy_threshold", -0.35)),
            min_travel_signal_score=float(raw.get("min_travel_signal_score", 0.30)),
            city_context_bonus=float(raw.get("city_context_bonus", 2.4)),
            type_alignment_bonus=float(raw.get("type_alignment_bonus", 1.35)),
            popularity_weight=float(raw.get("popularity_weight", 0.65)),
        )


@dataclass(frozen=True)
class DisambiguationEvidence:
    """Feature breakdown contributing to a candidate landmark's raw logit."""

    popularity_term: float
    city_context_term: float
    country_context_term: float
    transport_type_term: float
    spell_penalty_term: float
    override_applied: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "popularity_term": round(self.popularity_term, 4),
            "city_context_term": round(self.city_context_term, 4),
            "country_context_term": round(self.country_context_term, 4),
            "transport_type_term": round(self.transport_type_term, 4),
            "spell_penalty_term": round(self.spell_penalty_term, 4),
            "override_applied": self.override_applied,
        }


@dataclass(frozen=True)
class CandidateLandmark:
    """Scored and temperature-calibrated landmark candidate."""

    canonical_id: str
    canonical_name: str
    city_code: str
    city_name: str
    country_code: str
    entity_type: str
    iata_code: str
    raw_logit: float
    calibrated_prob: float
    evidence: DisambiguationEvidence

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_id": self.canonical_id,
            "canonical_name": self.canonical_name,
            "city_code": self.city_code,
            "city_name": self.city_name,
            "country_code": self.country_code,
            "entity_type": self.entity_type,
            "iata_code": self.iata_code,
            "raw_logit": round(self.raw_logit, 4),
            "calibrated_prob": round(self.calibrated_prob, 6),
            "evidence": self.evidence.to_dict(),
        }


@dataclass(frozen=True)
class MentionResolution:
    """Disambiguation ruling for a single geo mention span within the query."""

    mention_text: str
    token_indices: tuple[int, ...]
    span: CharSpan
    selected: CandidateLandmark | None
    candidates: tuple[CandidateLandmark, ...]
    top_confidence: float
    free_energy: float
    margin: float
    ambiguous: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "mention_text": self.mention_text,
            "token_indices": list(self.token_indices),
            "span": self.span.to_dict(),
            "selected": self.selected.to_dict() if self.selected else None,
            "top_confidence": round(self.top_confidence, 6),
            "free_energy": round(self.free_energy, 6),
            "margin": round(self.margin, 6),
            "ambiguous": self.ambiguous,
            "candidates": [cand.to_dict() for cand in self.candidates],
        }


@dataclass(frozen=True)
class DisambiguationDecision:
    """Query-level landmark disambiguation and OOD rejection ruling."""

    batch_id: str
    lexicon_checksum: str
    temperature: float
    resolutions: tuple[MentionResolution, ...]
    ood_rejected: bool
    ood_reason: str
    travel_signal_score: float
    top_confidence: float
    mean_free_energy: float
    context_cities: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "lexicon_checksum": self.lexicon_checksum,
            "temperature": round(self.temperature, 4),
            "ood_rejected": self.ood_rejected,
            "ood_reason": self.ood_reason,
            "travel_signal_score": round(self.travel_signal_score, 4),
            "top_confidence": round(self.top_confidence, 6),
            "mean_free_energy": round(self.mean_free_energy, 6),
            "context_cities": list(self.context_cities),
            "resolutions": [res.to_dict() for res in self.resolutions],
        }
