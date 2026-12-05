"""Log-sum-exp stabilized scoring (TRAP-31) and temperature/OOD calibration (TRAP-44)."""

from __future__ import annotations

import math
from typing import Sequence

from travel_intent_parser.geo_lexicon_hotload.contracts import GeoAliasEntry
from travel_intent_parser.landmark_disambiguator.contracts import (
    CalibrationConfig,
    CandidateLandmark,
    DisambiguationEvidence,
)


def stable_logsumexp(values: Sequence[float]) -> float:
    """Compute log(sum(exp(v))) stably across extreme finite logits without overflow (TRAP-31)."""
    if not values:
        raise ValueError("stable_logsumexp requires at least one finite logit")
    finite_vals: list[float] = []
    for val in values:
        if math.isnan(val):
            raise ValueError("NaN logit encountered in disambiguation scorer")
        if math.isinf(val):
            finite_vals.append(1e6 if val > 0 else -1e6)
        else:
            finite_vals.append(float(val))

    max_val = max(finite_vals)
    sum_exp = 0.0
    for val in finite_vals:
        shifted = val - max_val
        # Values below -745 underflow IEEE-754 float64 cleanly to 0.0 without error
        sum_exp += math.exp(shifted) if shifted > -745.0 else 0.0
    return max_val + math.log(max(sum_exp, 1e-300))


def temperature_calibrated_softmax(
    raw_logits: Sequence[float],
    temperature: float,
) -> tuple[list[float], float]:
    """Compute temperature-scaled probabilities and free energy using stable log-sum-exp (TRAP-31, TRAP-44)."""
    if not raw_logits:
        return [], 0.0
    safe_temp = max(0.05, float(temperature))
    scaled = [float(val) / safe_temp for val in raw_logits]
    lse = stable_logsumexp(scaled)
    probs = [math.exp(max(-745.0, val - lse)) for val in scaled]
    norm_sum = sum(probs)
    if norm_sum > 0.0:
        probs = [p / norm_sum for p in probs]
    # Helmholtz free energy: E(x) = -T * logsumexp(logits / T)
    free_energy = -safe_temp * lse
    return probs, free_energy


def sigmoid_confidence(raw_logit: float, temperature: float) -> float:
    """Overflow-safe logistic calibration for single-candidate absolute evidence (TRAP-31, TRAP-44)."""
    safe_temp = max(0.05, float(temperature))
    z = float(raw_logit) / safe_temp
    if z >= 0.0:
        return 1.0 / (1.0 + math.exp(-min(z, 700.0)))
    exp_z = math.exp(max(z, -700.0))
    return exp_z / (1.0 + exp_z)


def compute_candidate_logit(
    entry: GeoAliasEntry,
    context_cities: set[str],
    context_countries: set[str],
    preferred_entity_types: set[str],
    spell_edit_cost: float,
    config: CalibrationConfig,
    override_logit: float | None = None,
) -> tuple[float, DisambiguationEvidence]:
    """Combine popularity, co-occurring city/country context, and transport cues into raw logit."""
    pop_term = config.popularity_weight * (entry.popularity_score - 5.0)
    city_term = config.city_context_bonus if entry.city_code in context_cities else 0.0
    country_term = 1.15 if entry.country_code in context_countries else 0.0
    type_term = config.type_alignment_bonus if entry.entity_type in preferred_entity_types else 0.0
    spell_pen = -0.85 * max(0.0, spell_edit_cost)

    if override_logit is not None:
        raw_logit = float(override_logit)
        override_used = True
    else:
        raw_logit = pop_term + city_term + country_term + type_term + spell_pen
        override_used = False

    evidence = DisambiguationEvidence(
        popularity_term=pop_term,
        city_context_term=city_term,
        country_context_term=country_term,
        transport_type_term=type_term,
        spell_penalty_term=spell_pen,
        override_applied=override_used,
    )
    return raw_logit, evidence


def score_and_calibrate_candidates(
    entries: Sequence[GeoAliasEntry],
    context_cities: set[str],
    context_countries: set[str],
    preferred_entity_types: set[str],
    spell_edit_cost: float,
    config: CalibrationConfig,
    override_logits: dict[str, float] | None = None,
) -> tuple[tuple[CandidateLandmark, ...], float, float, float]:
    """Score candidates, apply log-sum-exp temperature softmax, and return confidence metrics."""
    if not entries:
        return (), 0.0, 0.0, 0.0

    overrides = override_logits or {}
    scored_pairs: list[tuple[GeoAliasEntry, float, DisambiguationEvidence]] = []
    for entry in entries:
        raw_logit, evidence = compute_candidate_logit(
            entry=entry,
            context_cities=context_cities,
            context_countries=context_countries,
            preferred_entity_types=preferred_entity_types,
            spell_edit_cost=spell_edit_cost,
            config=config,
            override_logit=overrides.get(entry.canonical_id),
        )
        scored_pairs.append((entry, raw_logit, evidence))

    raw_logits = [item[1] for item in scored_pairs]
    softmax_probs, free_energy = temperature_calibrated_softmax(raw_logits, config.temperature)

    calibrated_list: list[CandidateLandmark] = []
    for (entry, raw_logit, evidence), prob in zip(scored_pairs, softmax_probs):
        # For single-candidate mentions, calibrate absolute probability via temperature sigmoid
        effective_prob = sigmoid_confidence(raw_logit, config.temperature) if len(scored_pairs) == 1 else prob
        calibrated_list.append(
            CandidateLandmark(
                canonical_id=entry.canonical_id,
                canonical_name=entry.canonical_name,
                city_code=entry.city_code,
                city_name=entry.city_name,
                country_code=entry.country_code,
                entity_type=entry.entity_type,
                iata_code=entry.iata_code,
                raw_logit=raw_logit,
                calibrated_prob=effective_prob,
                evidence=evidence,
            )
        )

    calibrated_list.sort(key=lambda item: (-item.calibrated_prob, -item.raw_logit, item.canonical_id))
    top_conf = calibrated_list[0].calibrated_prob
    second_conf = calibrated_list[1].calibrated_prob if len(calibrated_list) > 1 else 0.0
    margin = max(0.0, top_conf - second_conf)
    return tuple(calibrated_list), top_conf, free_energy, margin


def evaluate_ood_rejection(
    resolution_count: int,
    top_confidence: float,
    mean_free_energy: float,
    travel_signal_score: float,
    config: CalibrationConfig,
) -> tuple[bool, str]:
    """Decide whether a query should be rejected as OOD based on calibrated confidence and energy (TRAP-44)."""
    if resolution_count == 0:
        if travel_signal_score < config.min_travel_signal_score:
            return True, "NO_TRAVEL_LANDMARK_OR_SIGNAL"
        return True, "NO_MATCHED_GEO_ENTITY"
    if top_confidence < config.ood_confidence_threshold:
        return True, "LOW_CALIBRATED_CONFIDENCE"
    if mean_free_energy > config.ood_energy_threshold and travel_signal_score < config.min_travel_signal_score:
        return True, "HIGH_FREE_ENERGY_OOD"
    return False, "IN_DISTRIBUTION"
