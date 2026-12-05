"""Service facade for travel typo rectification against active geo-lexicon."""

from __future__ import annotations

from travel_intent_parser.geo_lexicon_hotload.contracts import LexiconSnapshot
from travel_intent_parser.geo_lexicon_hotload.service import GeoLexiconHotloadService
from travel_intent_parser.multilang_segmenter.contracts import (
    ScriptCategory,
    SegmentationResult,
)
from travel_intent_parser.spell_rectifier.contracts import (
    BeamGuardConfig,
    RectificationReport,
    SpellCandidate,
    TokenCorrection,
)
from travel_intent_parser.spell_rectifier.phonetic_beam import (
    decode_beam_with_guards,
    rank_token_candidates,
)

NON_RECTIFIABLE_CATEGORIES = frozenset(
    {
        ScriptCategory.DATE_EXPR,
        ScriptCategory.CURRENCY_EXPR,
        ScriptCategory.STAR_EXPR,
        ScriptCategory.FLIGHT_NO,
        ScriptCategory.NUMBER,
        ScriptCategory.EMOJI,
        ScriptCategory.PUNCT,
    }
)

PROTECTED_CUE_WORDS = frozenset(
    {
        "from", "to", "fly", "flight", "hotel", "stay", "night", "nights", "cap", "budget",
        "business", "nearby", "star", "airport", "station", "rail", "silicon", "valley",
        "从", "到", "飞", "去", "往", "至", "住", "酒店", "商务酒店", "机票", "高铁", "火车",
        "附近", "预算", "以内", "封顶", "差标", "五星", "四星", "三星", "晚", "天",
        "から", "まで", "ホテル", "空港", "駅",
    }
)


class SpellRectifierService:
    """Rectifies multilingual travel typos using the live geo-lexicon vocabulary."""

    def __init__(
        self,
        lexicon_service: GeoLexiconHotloadService,
        config: BeamGuardConfig | None = None,
    ) -> None:
        self._lexicon_service = lexicon_service
        self._config = config or BeamGuardConfig()

    @property
    def config(self) -> BeamGuardConfig:
        return self._config

    def rectify(
        self,
        segmentation: SegmentationResult,
        snapshot: LexiconSnapshot | None = None,
    ) -> RectificationReport:
        """Rectify tokens from a SegmentationResult against the active lexicon snapshot."""
        active = snapshot or self._lexicon_service.active_snapshot()
        vocab = active.all_normalized_aliases()

        content_tokens = segmentation.content_tokens()
        bigram_protected: set[int] = set()
        for idx in range(len(content_tokens) - 1):
            pair_space = f"{content_tokens[idx].normalized} {content_tokens[idx + 1].normalized}"
            pair_tight = f"{content_tokens[idx].normalized}{content_tokens[idx + 1].normalized}"
            if pair_space in active.alias_index or pair_tight in active.alias_index:
                bigram_protected.add(idx)
                bigram_protected.add(idx + 1)

        step_candidates: list[tuple[str, list[SpellCandidate]]] = []
        total_length_rejections = 0

        for idx, tok in enumerate(content_tokens):
            if (
                idx in bigram_protected
                or tok.category in NON_RECTIFIABLE_CATEGORIES
                or tok.normalized in PROTECTED_CUE_WORDS
                or tok.normalized in active.alias_index
                or len(tok.normalized) < 2
            ):
                identity = SpellCandidate(tok.normalized, 0.0, False, 1.0)
                step_candidates.append((tok.normalized, [identity]))
                continue

            ranked, len_rej = rank_token_candidates(tok.normalized, vocab, self._config)
            total_length_rejections += len_rej
            step_candidates.append((tok.normalized, ranked))

        rectified_seq, chosen_cands, suppressed_flags, beam_score, rep_triggers = decode_beam_with_guards(
            step_candidates, self._config
        )

        corrections: list[TokenCorrection] = []
        corrected_count = 0
        for idx, tok in enumerate(content_tokens):
            chosen = chosen_cands[idx]
            suppressed = suppressed_flags[idx]
            changed = chosen.candidate_text != tok.normalized and not suppressed
            if changed:
                corrected_count += 1
            alternatives = tuple(
                cand for cand in step_candidates[idx][1] if cand.candidate_text != chosen.candidate_text
            )[:3]
            corrections.append(
                TokenCorrection(
                    token_index=tok.token_index,
                    original_surface=tok.surface,
                    original_normalized=tok.normalized,
                    rectified_text=chosen.candidate_text,
                    span=tok.span,
                    was_corrected=changed,
                    edit_cost=chosen.edit_cost,
                    phonetic_hit=chosen.phonetic_match,
                    repetition_suppressed=suppressed,
                    alternatives=alternatives,
                )
            )

        return RectificationReport(
            batch_id=active.batch_id,
            corrections=tuple(corrections),
            rectified_tokens=rectified_seq,
            corrected_count=corrected_count,
            repetition_guard_triggers=rep_triggers,
            length_guard_rejections=total_length_rejections,
            beam_score=beam_score,
        )
