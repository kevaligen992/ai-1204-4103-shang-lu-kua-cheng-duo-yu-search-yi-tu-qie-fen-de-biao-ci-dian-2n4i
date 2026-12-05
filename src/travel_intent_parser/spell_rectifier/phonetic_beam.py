"""Phonetic + weighted edit-distance typo rectifier with beam length/repetition guard (TRAP-49)."""

from __future__ import annotations

import math
from dataclasses import dataclass

from travel_intent_parser.spell_rectifier.contracts import (
    BeamGuardConfig,
    SpellCandidate,
)

# Common CJK travel homophone / near-homophone confusions (character -> canonical phonetic group)
CJK_HOMOPHONE_MAP: dict[str, str] = {
    "虹": "hong", "红": "hong", "洪": "hong",
    "桥": "qiao", "乔": "qiao", "巧": "qiao", "侨": "qiao",
    "浦": "pu", "普": "pu", "埔": "pu",
    "东": "dong", "冬": "dong", "董": "dong",
    "京": "jing", "经": "jing", "精": "jing",
    "羽": "yu", "雨": "yu", "宇": "yu",
    "田": "tian", "天": "tian", "甜": "tian",
    "成": "cheng", "城": "cheng", "程": "cheng",
    "都": "du", "督": "du",
    "府": "fu", "富": "fu", "福": "fu",
    "首": "shou", "手": "shou",
    "兴": "xing", "新": "xin", "心": "xin",
    "宿": "su", "素": "su",
    "樟": "zhang", "张": "zhang", "章": "zhang",
    "宜": "yi", "仪": "yi", "义": "yi",
    "关": "guan", "观": "guan",
    "西": "xi", "希": "xi",
    "朝": "chao", "潮": "chao",
    "阳": "yang", "杨": "yang",
    "中": "zhong", "忠": "zhong",
    "山": "shan", "杉": "shan",
    "公": "gong", "工": "gong",
    "园": "yuan", "院": "yuan", "源": "yuan",
    "上": "shang", "尚": "shang",
    "海": "hai", "害": "hai",
    "北": "bei", "倍": "bei",
    "深": "shen", "申": "shen",
    "圳": "zhen", "镇": "zhen", "震": "zhen",
}

# QWERTY neighbor keys for reduced substitution cost
QWERTY_NEIGHBORS: dict[str, str] = {
    "q": "wa", "w": "qesa", "e": "wrsd", "r": "etdf", "t": "ryfg", "y": "tugh",
    "u": "yihj", "i": "uojk", "o": "ipkl", "p": "ol",
    "a": "qwsz", "s": "awedxz", "d": "serfcx", "f": "drtgvc", "g": "ftyhbv",
    "h": "gyujnb", "j": "huikmn", "k": "jiolm", "l": "kop",
    "z": "asx", "x": "zsdc", "c": "xdfv", "v": "cfgb", "b": "vghn", "n": "bhjm", "m": "njk",
}


def phonetic_signature(text: str) -> str:
    """Build a fuzzy phonetic key collapsing CN homophones and Pinyin fuzzy initials/finals."""
    low = text.strip().lower()
    if not low:
        return ""
    if any(ord(ch) > 127 for ch in low):
        parts = [CJK_HOMOPHONE_MAP.get(ch, ch) for ch in low if not ch.isspace()]
        return "|".join(parts)

    # Collapse repeated ASCII letters (e.g. hanedaa -> haneda, pudongg -> pudong)
    deduped_chars: list[str] = []
    for ch in low:
        if ch.isalnum() and (not deduped_chars or deduped_chars[-1] != ch):
            deduped_chars.append(ch)
    s = "".join(deduped_chars)
    for src, dst in (
        ("zh", "z"),
        ("ch", "c"),
        ("sh", "s"),
        ("ang", "an"),
        ("eng", "en"),
        ("ing", "in"),
        ("iao", "io"),
    ):
        s = s.replace(src, dst)
    return s


def weighted_damerau_distance(source: str, target: str) -> float:
    """Compute Damerau-Levenshtein distance with QWERTY and phonetic-weighted substitutions."""
    if source == target:
        return 0.0
    m, n = len(source), len(target)
    if m == 0:
        return float(n)
    if n == 0:
        return float(m)

    dp = [[0.0] * (n + 1) for _ in range(m + 1)]
    for i in range(m + 1):
        dp[i][0] = float(i)
    for j in range(n + 1):
        dp[0][j] = float(j)

    for i in range(1, m + 1):
        s_ch = source[i - 1]
        for j in range(1, n + 1):
            t_ch = target[j - 1]
            if s_ch == t_ch:
                sub_cost = 0.0
            elif CJK_HOMOPHONE_MAP.get(s_ch) and CJK_HOMOPHONE_MAP.get(s_ch) == CJK_HOMOPHONE_MAP.get(t_ch):
                sub_cost = 0.35
            elif t_ch in QWERTY_NEIGHBORS.get(s_ch, ""):
                sub_cost = 0.65
            else:
                sub_cost = 1.0

            del_cost = 0.55 if (i >= 2 and source[i - 1] == source[i - 2]) else 1.0
            ins_cost = 0.75 if t_ch in "aeiou" else 1.0

            best = min(
                dp[i - 1][j] + del_cost,
                dp[i][j - 1] + ins_cost,
                dp[i - 1][j - 1] + sub_cost,
            )
            if i > 1 and j > 1 and source[i - 1] == target[j - 2] and source[i - 2] == target[j - 1]:
                best = min(best, dp[i - 2][j - 2] + 0.6)
            dp[i][j] = best
    return dp[m][n]


def rank_token_candidates(
    token_norm: str,
    vocabulary: tuple[str, ...],
    config: BeamGuardConfig,
) -> tuple[list[SpellCandidate], int]:
    """Generate length-guarded typo candidates for a single token against active lexicon aliases."""
    if not token_norm or token_norm in vocabulary:
        return [SpellCandidate(token_norm, 0.0, True, 1.0)], 0

    src_len = max(1, len(token_norm))
    src_phonetic = phonetic_signature(token_norm)
    src_is_cjk = any(ord(c) > 127 for c in token_norm)
    length_rejections = 0
    accepted: list[SpellCandidate] = []

    for vocab_term in vocabulary:
        if " " in vocab_term:
            continue
        term_is_cjk = any(ord(c) > 127 for c in vocab_term)
        if src_is_cjk != term_is_cjk:
            continue

        ratio = len(vocab_term) / src_len
        if ratio > config.max_length_ratio or ratio < config.min_length_ratio:
            if abs(len(vocab_term) - src_len) <= 4:
                length_rejections += 1
            continue

        dist = weighted_damerau_distance(token_norm, vocab_term)
        phon_hit = bool(src_phonetic and src_phonetic == phonetic_signature(vocab_term))
        effective_cost = max(0.0, dist - (0.55 if phon_hit else 0.0))
        # Guard against aggressive edits on short tokens or unrelated CJK morphemes
        if src_len <= 2 and not phon_hit and dist > 0.6:
            continue
        if src_is_cjk:
            cjk_cap = 1.05 if src_len <= 3 else 1.45
            if not phon_hit and dist > cjk_cap:
                continue
        elif src_len == 3 and len(vocab_term) == 3 and not phon_hit and dist >= 1.0:
            continue
        if effective_cost <= config.max_edit_distance:
            accepted.append(
                SpellCandidate(
                    candidate_text=vocab_term,
                    edit_cost=effective_cost,
                    phonetic_match=phon_hit,
                    length_ratio=ratio,
                )
            )

    accepted.sort(key=lambda item: (item.edit_cost, not item.phonetic_match, abs(1.0 - item.length_ratio), item.candidate_text))
    # Always preserve the untouched identity option as fallback
    if not any(item.candidate_text == token_norm for item in accepted):
        fallback_cost = 1.65 if accepted else 0.0
        accepted.append(SpellCandidate(token_norm, fallback_cost, False, 1.0))
    return accepted[: config.beam_width], length_rejections


@dataclass(frozen=True)
class _BeamState:
    sequence: tuple[str, ...]
    chosen_candidates: tuple[SpellCandidate, ...]
    suppressed_flags: tuple[bool, ...]
    cumulative_cost: float
    repetition_triggers: int


def decode_beam_with_guards(
    token_candidates: list[tuple[str, list[SpellCandidate]]],
    config: BeamGuardConfig,
) -> tuple[tuple[str, ...], tuple[SpellCandidate, ...], tuple[bool, ...], float, int]:
    """Beam decode token corrections with length-ratio and n-gram repetition guards (TRAP-49)."""
    if not token_candidates:
        return (), (), (), 0.0, 0

    beams: list[_BeamState] = [
        _BeamState(
            sequence=(),
            chosen_candidates=(),
            suppressed_flags=(),
            cumulative_cost=0.0,
            repetition_triggers=0,
        )
    ]

    for raw_norm, candidates in token_candidates:
        next_beams: list[_BeamState] = []
        step_options = candidates[: max(1, config.max_token_expansion)]
        for state in beams:
            for cand in step_options:
                # Check repetition guard: count consecutive or recent n-gram repeats
                recent_window = state.sequence[-max(2, config.max_repeat_ngram * 2) :]
                consecutive_repeats = 0
                for prev in reversed(state.sequence):
                    if prev == cand.candidate_text:
                        consecutive_repeats += 1
                    else:
                        break
                window_hits = recent_window.count(cand.candidate_text)
                is_redundant_repeat = consecutive_repeats >= 1 or window_hits >= config.max_repeat_ngram

                if is_redundant_repeat and cand.candidate_text != "":
                    # Suppress degenerate repeated token while charging controlled repetition penalty
                    next_cost = state.cumulative_cost + cand.edit_cost + config.repetition_penalty
                    next_beams.append(
                        _BeamState(
                            sequence=state.sequence,
                            chosen_candidates=state.chosen_candidates + (cand,),
                            suppressed_flags=state.suppressed_flags + (True,),
                            cumulative_cost=next_cost,
                            repetition_triggers=state.repetition_triggers + 1,
                        )
                    )
                    # Also allow keeping raw token if different from candidate
                    if raw_norm != cand.candidate_text and raw_norm not in recent_window:
                        alt = SpellCandidate(raw_norm, cand.edit_cost + 0.8, False, 1.0)
                        next_beams.append(
                            _BeamState(
                                sequence=state.sequence + (raw_norm,),
                                chosen_candidates=state.chosen_candidates + (alt,),
                                suppressed_flags=state.suppressed_flags + (False,),
                                cumulative_cost=state.cumulative_cost + alt.edit_cost,
                                repetition_triggers=state.repetition_triggers,
                            )
                        )
                else:
                    # Mild length-deviation penalty when candidate alters character length
                    len_dev_penalty = 0.25 * abs(1.0 - cand.length_ratio)
                    next_beams.append(
                        _BeamState(
                            sequence=state.sequence + (cand.candidate_text,),
                            chosen_candidates=state.chosen_candidates + (cand,),
                            suppressed_flags=state.suppressed_flags + (False,),
                            cumulative_cost=state.cumulative_cost + cand.edit_cost + len_dev_penalty,
                            repetition_triggers=state.repetition_triggers,
                        )
                    )

        # Length-normalized pruning keeps beam bounded and prevents long noisy expansion bias
        next_beams.sort(
            key=lambda st: (
                st.cumulative_cost / max(1.0, math.sqrt(len(st.chosen_candidates))),
                len(st.sequence),
                st.sequence,
            )
        )
        beams = next_beams[: config.beam_width]

    best = beams[0]
    norm_score = round(-best.cumulative_cost / max(1, len(best.chosen_candidates)), 4)
    return (
        best.sequence,
        best.chosen_candidates,
        best.suppressed_flags,
        norm_score,
        best.repetition_triggers,
    )
