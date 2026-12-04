from __future__ import annotations

import re
import threading
import unicodedata
from typing import Sequence

from .contracts import (
    CLUE_STATUS_ACTIVE,
    CLUE_STATUS_SUPPRESSED,
    ContextClue,
    CorefResolution,
    CorrectionBooking,
    CorrectionRejection,
    DialogTurnRecord,
    EntityMention,
    NormalizedCharMap,
    PROVENANCE_CORRECTION_REPLACEMENT,
    PROVENANCE_COREF_PROJECTION,
    PROVENANCE_DIRECT_MENTION,
    REJECT_REASON_MISSING_REPLACEMENT,
    REJECT_REASON_REPLACEMENT_UNKNOWN,
    REJECT_REASON_SAME_LAB,
    REJECT_REASON_TARGET_NOT_FOUND,
    REJECT_REASON_TARGET_TURN_OUT_OF_RANGE,
    ResolvedDialogQuery,
    TokenSpan,
)

MEDICAL_TOKEN_RE = re.compile(
    r"(?:[≥≤><±~～]\s*\d+(?:\.\d+)?(?:\s*(?:×uln|mg|ml/min(?:/1\.73m2)?|μmol/l|umol/l|mmol/l|pg/ml|%|周|天|岁|分))?)"
    r"|(?:[a-z][a-z0-9]*(?:[-/_][a-z0-9]+)+)"
    r"|(?:[a-z][a-z0-9]{1,})"
    r"|(?:\d+(?:\.\d+)?)"
    r"|(?:[一-鿿]+)"
)

PROTOCOL_PATTERN = re.compile(r"\b(?:onco|cardio|neuro|immuno|trial)-[0-9]{4}-[a-z0-9]+\b", re.IGNORECASE)

BIOMARKER_LEXICON: tuple[tuple[str, str], ...] = (
    ("egfr", "eGFR"),
    ("肌酐清除率", "eGFR"),
    ("肾功能", "肾功能 eGFR"),
    ("血清肌酐", "血清肌酐"),
    ("总胆红素", "总胆红素"),
    ("μmol/l", "μmol/L"),
    ("umol/l", "μmol/L"),
    ("alt/ast", "ALT/AST"),
    ("ecog", "ECOG"),
    ("lvef", "LVEF"),
    ("nt-probnp", "NT-proBNP"),
    ("血钾", "血钾"),
    ("高钾血症", "高钾血症"),
    ("ctdna-mrd", "ctDNA-MRD"),
)

CLINICAL_CONDITION_LEXICON: tuple[tuple[str, str], ...] = (
    ("脑转移", "脑转移"),
    ("中枢神经转移", "脑转移"),
    ("免疫检查点抑制剂", "抗PD-1/PD-L1"),
    ("pd-1", "PD-1/PD-L1"),
    ("pd-l1", "PD-1/PD-L1"),
    ("洗脱期", "洗脱期"),
    ("安慰剂", "安慰剂"),
    ("避光输液袋", "避光输液袋"),
    ("非盲药师", "非盲药师"),
    ("盲底", "盲底"),
)

COREF_TRIGGERS: tuple[tuple[str, str], ...] = (
    ("这项指标", "biomarker"),
    ("该指标", "biomarker"),
    ("这项肾功能指标", "biomarker"),
    ("上述阈值", "biomarker"),
    ("上述指标", "biomarker"),
    ("该方案", "protocol"),
    ("上述方案", "protocol"),
    ("本方案", "protocol"),
    ("那个排除项", "condition"),
    ("该排除项", "condition"),
    ("上述排除标准", "condition"),
    ("脑转移排除项", "condition"),
)

# TRAP-61: Chinese correction directive patterns evaluated on NFKC+casefold normalized text.
# NFKC folds fullwidth punctuation (：，（）) to ASCII forms, so both widths are accepted.
# Each pattern exposes named groups: target (required), replacement (required), turn (optional).
CORRECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:更正|纠正|修正|勘误)[:：]?\s*第\s*(?P<turn>[0-9]+)\s*轮的(?P<target>.+?)"
        r"(?:录错|写错|填错|输错|记错|有误|不对)了?[，,]?\s*应为[:：]?\s*"
        r"(?P<replacement>.+?)(?=[。．；;，,]|$)"
    ),
    re.compile(
        r"第\s*(?P<turn>[0-9]+)\s*轮的(?P<target>.+?)(?:录错|写错|填错|输错|记错|有误|不对)了?"
        r"[，,]?\s*(?:更正|纠正|修正|改为|应为)[:：]?\s*"
        r"(?P<replacement>.+?)(?=[。．；;，,]|$)"
    ),
    re.compile(
        r"(?:前文|前面|之前|上一轮|前述)的?(?P<target>.+?)"
        r"(?:录错|写错|填错|输错|记错|有误|不对)了?"
        r"[，,]?\s*(?:更正|纠正|修正|改为|应为)[:：]?\s*"
        r"(?P<replacement>.+?)(?=[。．；;，,]|$)"
    ),
    re.compile(
        r"(?:前文|前面|之前|前述)的?(?P<target>.+?)应为[:：]?\s*"
        r"(?P<replacement>.+?)(?=[。．；;，,]|$)"
    ),
)

# Noise fragments that must never be mistaken for laboratory items.
NON_LAB_TERMS: frozenset[str] = frozenset({"μmol/L"})


def build_normalized_char_map(raw_text: str) -> NormalizedCharMap:
    """TRAP-45: build exact NFKC + casefold mapping back to original Python char [start, end) spans."""
    normalized_chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []

    idx = 0
    length = len(raw_text)
    while idx < length:
        cluster_start = idx
        cluster_end = idx + 1
        while cluster_end < length and unicodedata.combining(raw_text[cluster_end]) != 0:
            cluster_end += 1
        cluster = raw_text[cluster_start:cluster_end]
        nfkd = unicodedata.normalize("NFKD", cluster)
        stripped_marks = "".join(ch for ch in nfkd if unicodedata.combining(ch) == 0)
        if not stripped_marks:
            stripped_marks = unicodedata.normalize("NFKC", cluster)
        else:
            stripped_marks = unicodedata.normalize("NFKC", stripped_marks)
        lowered = stripped_marks.lower()
        lowered = lowered.replace("µ", "μ").replace("％", "%").replace("（", "(").replace("）", ")")
        for piece in lowered:
            normalized_chars.append(piece)
            starts.append(cluster_start)
            ends.append(cluster_end)
        idx = cluster_end

    return NormalizedCharMap(
        raw_text=raw_text,
        normalized_text="".join(normalized_chars),
        norm_to_raw_start=tuple(starts),
        norm_to_raw_end=tuple(ends),
    )


def tokenize_with_offsets(raw_text: str, include_cjk_bigrams: bool = True) -> tuple[TokenSpan, ...]:
    """TRAP-45: produce mixed CJK/English/medical-symbol tokens with exact raw [start, end) offsets."""
    char_map = build_normalized_char_map(raw_text)
    spans: list[TokenSpan] = []
    for match in MEDICAL_TOKEN_RE.finditer(char_map.normalized_text):
        norm_start, norm_end = match.span()
        norm_tok = match.group(0).strip()
        if not norm_tok:
            continue
        raw_start, raw_end = char_map.project_span(norm_start, norm_end)
        raw_slice = raw_text[raw_start:raw_end]
        if re.fullmatch(r"[一-鿿]+", norm_tok):
            spans.append(
                TokenSpan(
                    token=raw_slice,
                    normalized_token=norm_tok,
                    start=raw_start,
                    end=raw_end,
                    raw_slice=raw_slice,
                    kind="cjk_phrase",
                )
            )
            if include_cjk_bigrams and len(norm_tok) >= 2:
                for offset in range(len(norm_tok) - 1):
                    bi_start, bi_end = char_map.project_span(norm_start + offset, norm_start + offset + 2)
                    bi_raw = raw_text[bi_start:bi_end]
                    spans.append(
                        TokenSpan(
                            token=bi_raw,
                            normalized_token=norm_tok[offset : offset + 2],
                            start=bi_start,
                            end=bi_end,
                            raw_slice=bi_raw,
                            kind="cjk_bigram",
                        )
                    )
        else:
            kind = "medical_threshold" if norm_tok[0] in "≥≤><±~～" else "latin_or_num"
            spans.append(
                TokenSpan(
                    token=raw_slice,
                    normalized_token=norm_tok.replace(" ", ""),
                    start=raw_start,
                    end=raw_end,
                    raw_slice=raw_slice,
                    kind=kind,
                )
            )
            if kind == "medical_threshold":
                for unit_match in re.finditer(r"(?:μmol/l|umol/l|mmol/l|ml/min(?:/1\.73m2)?|pg/ml|×uln|mg)", norm_tok):
                    u_start, u_end = char_map.project_span(
                        norm_start + unit_match.start(),
                        norm_start + unit_match.end(),
                    )
                    u_raw = raw_text[u_start:u_end]
                    spans.append(
                        TokenSpan(
                            token=u_raw,
                            normalized_token=unit_match.group(0),
                            start=u_start,
                            end=u_end,
                            raw_slice=u_raw,
                            kind="medical_unit",
                        )
                    )
    return tuple(spans)


def raw_text_slice(text: str, start: int, end: int) -> str:
    return text[start:end]


def _merge_spans(spans: Sequence[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    ordered = sorted(spans)
    merged: list[list[int]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return tuple((start, end) for start, end in merged)


def _redact_spans(raw_text: str, spans: Sequence[tuple[int, int]]) -> str:
    redacted_parts: list[str] = []
    cursor = 0
    for start, end in _merge_spans(spans):
        redacted_parts.append(raw_text[cursor:start])
        redacted_parts.append("［更正停用］")
        cursor = end
    redacted_parts.append(raw_text[cursor:])
    return "".join(redacted_parts)


def _mention_in_span(mention: EntityMention, spans: Sequence[tuple[int, int]]) -> bool:
    for start, end in spans:
        if mention.start >= start and mention.end <= end:
            return True
    return False


class DialogCorefTrackerService:
    """Tracks multi-turn CRC eligibility dialog history and resolves anaphoric follow-ups.

    TRAP-61: additionally accepts biomarker correction directives, keeps a session-level
    correction ledger, and adjudicates which contextual retrieval clues remain usable after
    a correction instead of blindly disabling whole turns or rewriting single utterances.
    """

    def __init__(self, max_history_turns: int = 6) -> None:
        if max_history_turns < 1:
            raise ValueError("max_history_turns must be >= 1")
        self.max_history_turns = max_history_turns
        self._sessions: dict[str, list[DialogTurnRecord]] = {}
        self._turn_counters: dict[str, int] = {}
        self._correction_ledgers: dict[str, list[CorrectionBooking]] = {}
        self._session_locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    # ------------------------------------------------------------------ parsing
    def extract_mentions(self, raw_text: str) -> tuple[EntityMention, ...]:
        char_map = build_normalized_char_map(raw_text)
        mentions: list[EntityMention] = []
        seen_keys: set[tuple[str, int, int]] = set()

        for match in PROTOCOL_PATTERN.finditer(char_map.normalized_text):
            raw_start, raw_end = char_map.project_span(match.start(), match.end())
            key = ("protocol", raw_start, raw_end)
            if key not in seen_keys:
                seen_keys.add(key)
                mentions.append(
                    EntityMention(
                        category="protocol",
                        canonical_value=raw_text[raw_start:raw_end].upper(),
                        raw_text=raw_text[raw_start:raw_end],
                        start=raw_start,
                        end=raw_end,
                    )
                )

        for category, lexicon in (("biomarker", BIOMARKER_LEXICON), ("condition", CLINICAL_CONDITION_LEXICON)):
            for pattern, canonical in lexicon:
                start_cursor = 0
                while True:
                    pos = char_map.normalized_text.find(pattern, start_cursor)
                    if pos == -1:
                        break
                    raw_start, raw_end = char_map.project_span(pos, pos + len(pattern))
                    key = (category, raw_start, raw_end)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        mentions.append(
                            EntityMention(
                                category=category,
                                canonical_value=canonical,
                                raw_text=raw_text[raw_start:raw_end],
                                start=raw_start,
                                end=raw_end,
                            )
                        )
                    start_cursor = pos + len(pattern)

        mentions.sort(key=lambda item: (item.start, item.end, item.category))
        return tuple(mentions)

    def _lock_for(self, session_id: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self._session_locks[session_id] = lock
            return lock

    def _find_biomarker_in_fragment(
        self,
        fragment_norm: str,
        fragment_norm_start: int,
        char_map: NormalizedCharMap,
    ) -> EntityMention | None:
        """Resolve the single laboratory item a correction fragment points at."""
        candidates: list[EntityMention] = []
        seen: set[tuple[int, int]] = set()
        for pattern, canonical in BIOMARKER_LEXICON:
            if canonical in NON_LAB_TERMS:
                continue
            cursor = 0
            while True:
                pos = fragment_norm.find(pattern, cursor)
                if pos == -1:
                    break
                abs_pos = fragment_norm_start + pos
                raw_start, raw_end = char_map.project_span(abs_pos, abs_pos + len(pattern))
                if (raw_start, raw_end) not in seen:
                    seen.add((raw_start, raw_end))
                    candidates.append(
                        EntityMention(
                            category="biomarker",
                            canonical_value=canonical,
                            raw_text=char_map.raw_text[raw_start:raw_end],
                            start=raw_start,
                            end=raw_end,
                        )
                    )
                cursor = pos + len(pattern)
        # Longest match wins so "肌酐清除率"/"alt/ast" are preferred over incidental substrings.
        candidates.sort(key=lambda item: (-(item.end - item.start), item.start))
        return candidates[0] if candidates else None

    def _parse_correction_directives(
        self,
        raw_query: str,
        history: Sequence[DialogTurnRecord],
        booked_turn_no: int,
    ) -> tuple[list[CorrectionBooking], list[CorrectionRejection], list[tuple[int, int]]]:
        """Extract correction directives, validating targets against recorded dialog history."""
        char_map = build_normalized_char_map(raw_query)
        bookings: list[CorrectionBooking] = []
        rejections: list[CorrectionRejection] = []
        directive_spans: list[tuple[int, int]] = []
        matched_norm_spans: list[tuple[int, int]] = []
        history_turn_nos = {record.turn_no for record in history}

        for pattern in CORRECTION_PATTERNS:
            cursor = 0
            while True:
                match = pattern.search(char_map.normalized_text, cursor)
                if match is None:
                    break
                norm_start, norm_end = match.span()
                cursor = norm_end
                if any(not (norm_end <= s or norm_start >= e) for s, e in matched_norm_spans):
                    continue
                matched_norm_spans.append((norm_start, norm_end))
                raw_start, raw_end = char_map.project_span(norm_start, norm_end)
                directive_raw = raw_text_slice(raw_query, raw_start, raw_end)

                turn_group = match.groupdict().get("turn")
                target_turn = int(turn_group) if turn_group else 0

                target_fragment = match.group("target").strip()
                replacement_fragment = match.group("replacement").strip()
                target_norm_start = match.start("target")
                replacement_norm_start = match.start("replacement")
                target_mention = self._find_biomarker_in_fragment(
                    target_fragment, target_norm_start, char_map
                )
                replacement_mention = self._find_biomarker_in_fragment(
                    replacement_fragment, replacement_norm_start, char_map
                )

                def _reject(reason_code: str, message: str) -> None:
                    rejections.append(
                        CorrectionRejection(
                            raw_text=directive_raw,
                            start=raw_start,
                            end=raw_end,
                            target_value=target_mention.canonical_value if target_mention else "",
                            replacement_value=(
                                replacement_mention.canonical_value if replacement_mention else ""
                            ),
                            target_turn_no=target_turn,
                            reason_code=reason_code,
                            reason_message=message,
                            booked_turn_no=booked_turn_no,
                        )
                    )
                    directive_spans.append((raw_start, raw_end))

                if replacement_mention is None:
                    if target_mention is None:
                        _reject(
                            REJECT_REASON_MISSING_REPLACEMENT,
                            "更正指令缺少可识别的原化验项与更正后化验项，未入账，沿原对话继续。",
                        )
                    else:
                        _reject(
                            REJECT_REASON_REPLACEMENT_UNKNOWN,
                            f"更正后的化验项“{replacement_fragment}”不在化验词表内，更正未入账，保留旧版。",
                        )
                    continue
                if target_mention is None:
                    _reject(
                        REJECT_REASON_TARGET_NOT_FOUND,
                        f"未能识别需要更正的原化验项“{target_fragment}”，更正未入账，保留旧版。",
                    )
                    continue
                if target_mention.canonical_value == replacement_mention.canonical_value:
                    _reject(
                        REJECT_REASON_SAME_LAB,
                        "原化验项与更正后化验项相同，无实质更正，未入账。",
                    )
                    continue
                if target_turn and target_turn not in history_turn_nos:
                    _reject(
                        REJECT_REASON_TARGET_TURN_OUT_OF_RANGE,
                        f"第 {target_turn} 轮不存在于当前会话，更正目标轮次越界，未入账。",
                    )
                    continue

                assertion_turn = self._locate_assertion_turn(
                    history=history,
                    target_value=target_mention.canonical_value,
                    target_turn=target_turn,
                )
                if assertion_turn == 0:
                    _reject(
                        REJECT_REASON_TARGET_NOT_FOUND,
                        f"历史对话中未找到化验项“{target_mention.canonical_value}”的原始录入，更正未入账。",
                    )
                    continue

                bookings.append(
                    CorrectionBooking(
                        target_value=target_mention.canonical_value,
                        replacement_value=replacement_mention.canonical_value,
                        target_turn_no=target_turn,
                        assertion_turn_no=assertion_turn,
                        booked_turn_no=booked_turn_no,
                        target_raw_text=target_mention.raw_text,
                        replacement_raw_text=replacement_mention.raw_text,
                        directive_raw_text=directive_raw,
                        directive_start=raw_start,
                        directive_end=raw_end,
                    )
                )
                directive_spans.append((raw_start, raw_end))

        bookings.sort(key=lambda item: (item.directive_start, item.target_value))
        rejections.sort(key=lambda item: (item.start, item.target_value))
        return bookings, rejections, _merge_spans(directive_spans)

    @staticmethod
    def _locate_assertion_turn(
        history: Sequence[DialogTurnRecord],
        target_value: str,
        target_turn: int,
    ) -> int:
        for record in reversed(history):
            if target_turn and record.turn_no != target_turn:
                continue
            if any(
                mention.category == "biomarker" and mention.canonical_value == target_value
                for mention in record.mentions
            ):
                return record.turn_no
        if target_turn:
            return 0
        # Unnumbered correction: most recent prior assertion of that lab item.
        for record in reversed(history):
            if any(
                mention.category == "biomarker" and mention.canonical_value == target_value
                for mention in record.mentions
            ):
                return record.turn_no
        return 0

    # ------------------------------------------------------------- adjudication
    def _effective_mentions_for(
        self,
        record: DialogTurnRecord,
        redaction_spans: Sequence[tuple[int, int]],
    ) -> tuple[EntityMention, ...]:
        base = record.effective_mentions or record.mentions
        if not redaction_spans:
            return tuple(base)
        return tuple(
            mention for mention in base if not _mention_in_span(mention, redaction_spans)
        )

    def _adjudicate(
        self,
        session_id: str,
        history: Sequence[DialogTurnRecord],
        current_turn_no: int,
        current_raw_query: str,
        current_mentions: tuple[EntityMention, ...],
        current_redactions: Sequence[tuple[int, int]],
        new_bookings: Sequence[CorrectionBooking],
        rejected_directive_spans: Sequence[tuple[int, int]],
        default_protocol_id: str,
    ) -> tuple[
        tuple[ContextClue, ...],
        tuple[ContextClue, ...],
        dict[str, tuple[str, int]],
        tuple[EntityMention, ...],
    ]:
        """System-side adjudication: tainted clues are suppressed; independent reaffirmations survive."""
        ledger = list(self._correction_ledgers.get(session_id, ()))
        ledger.extend(new_bookings)

        # Effective direct mentions per recorded turn (booked corrections already redact prior turns).
        effective_by_turn: dict[int, tuple[EntityMention, ...]] = {}
        for record in history:
            effective_by_turn[record.turn_no] = self._effective_mentions_for(
                record, record.redaction_spans
            )

        # Accepted correction replacements are effective mentions of their booking turn, so
        # subsequent anaphora inside adjudication can anchor on the corrected lab. A later
        # re-correction of the same assertion retires the earlier replacement.
        superseded_replacement_values: set[str] = set()
        booking_chains: dict[tuple[int, str], list[CorrectionBooking]] = {}
        for booking in ledger:
            chain = booking_chains.setdefault(
                (booking.assertion_turn_no, booking.target_value), []
            )
            if chain:
                superseded_replacement_values.add(chain[-1].replacement_value)
            chain.append(booking)
        synthetic_by_turn: dict[int, list[EntityMention]] = {}
        for booking in ledger:
            if booking.replacement_value in superseded_replacement_values:
                continue
            synthetic_by_turn.setdefault(booking.booked_turn_no, []).append(
                EntityMention(
                    category="biomarker",
                    canonical_value=booking.replacement_value,
                    raw_text=booking.replacement_raw_text,
                    start=booking.directive_start,
                    end=booking.directive_end,
                )
            )
        for turn_no, synthetic_mentions in synthetic_by_turn.items():
            if turn_no == current_turn_no:
                continue
            existing = list(effective_by_turn.get(turn_no, ()))
            present = {(m.category, m.canonical_value) for m in existing}
            for synth in synthetic_mentions:
                if (synth.category, synth.canonical_value) not in present:
                    existing.append(synth)
            effective_by_turn[turn_no] = tuple(existing)

        current_effective = tuple(
            mention
            for mention in current_mentions
            if not _mention_in_span(mention, current_redactions)
            and not _mention_in_span(mention, rejected_directive_spans)
            and not (
                mention.category == "biomarker"
                and any(booking.target_value == mention.canonical_value for booking in new_bookings)
            )
        )
        # Newly booked replacements are also first-class effective mentions of this turn.
        current_mentions_view = list(current_effective)
        current_present = {(m.category, m.canonical_value) for m in current_mentions_view}
        for booking in new_bookings:
            synth = EntityMention(
                category="biomarker",
                canonical_value=booking.replacement_value,
                raw_text=booking.replacement_raw_text,
                start=booking.directive_start,
                end=booking.directive_end,
            )
            if (synth.category, synth.canonical_value) not in current_present:
                current_mentions_view.append(synth)
                current_present.add((synth.category, synth.canonical_value))
        effective_by_turn[current_turn_no] = tuple(current_mentions_view)
        current_effective = tuple(current_mentions_view)

        # Values whose original assertion was superseded by an accepted correction must never
        # re-enter retrieval through anaphoric projection (no pre-/post-correction mixing).
        corrected_targets = {
            (booking.assertion_turn_no, booking.target_value): booking for booking in ledger
        }

        # Direct clues with reaffirmation tracking across the effective view. The tainted
        # original assertion and later independent reaffirmations are tracked separately.
        direct_index: dict[tuple[str, str], dict[str, Any]] = {}
        for turn_no in sorted(effective_by_turn):
            for mention in effective_by_turn[turn_no]:
                key = (mention.category, mention.canonical_value)
                entry = direct_index.get(key)
                tainted_original = (
                    mention.category == "biomarker"
                    and (turn_no, mention.canonical_value) in corrected_targets
                )
                if entry is None:
                    entry = {
                        "first_turn": turn_no,
                        "reaffirmed": [] if turn_no == current_turn_no else [turn_no],
                        "tainted_turns": set(),
                        "reaffirm_turns": set(),
                    }
                    direct_index[key] = entry
                if tainted_original:
                    entry["tainted_turns"].add(turn_no)
                elif turn_no != current_turn_no:
                    entry["reaffirm_turns"].add(turn_no)
                    if turn_no not in entry["reaffirmed"]:
                        entry["reaffirmed"].append(turn_no)

        active_clues: list[ContextClue] = []
        suppressed_clues: list[ContextClue] = []
        active_lookup: dict[str, tuple[str, int]] = {}

        def _add_direct(mention: EntityMention, turn_no: int, provenance: str) -> None:
            key = (mention.category, mention.canonical_value)
            entry = direct_index.get(key)
            reaffirmed = tuple(entry["reaffirmed"]) if entry else ()
            # For a corrected lab, only post-correction reaffirmation turns are valid grounds;
            # the tainted original assertion turn must never appear on an active clue.
            tainted = bool(entry and entry.get("tainted_turns"))
            clean_reaffirmed = tuple(
                t for t in reaffirmed if not (tainted and t in entry["tainted_turns"])
            )
            basis_turns = (turn_no, *[t for t in clean_reaffirmed if t != turn_no])
            clue = ContextClue(
                value=mention.canonical_value,
                category=mention.category,
                status=CLUE_STATUS_ACTIVE,
                provenance=provenance,
                source_turn_no=turn_no,
                assertion_turn_no=(
                    min(clean_reaffirmed) if (tainted and clean_reaffirmed)
                    else (entry["first_turn"] if entry else turn_no)
                ),
                reaffirmed_turn_nos=clean_reaffirmed,
                basis_turn_nos=tuple(dict.fromkeys(basis_turns)),
            )
            active_clues.append(clue)
            active_lookup.setdefault(mention.canonical_value, (mention.category, turn_no))

        # 1) Accepted correction replacements are first-class active clues.
        for booking in new_bookings:
            clue = ContextClue(
                value=booking.replacement_value,
                category="biomarker",
                status=CLUE_STATUS_ACTIVE,
                provenance=PROVENANCE_CORRECTION_REPLACEMENT,
                source_turn_no=current_turn_no,
                assertion_turn_no=current_turn_no,
                reaffirmed_turn_nos=(),
                basis_turn_nos=(current_turn_no, booking.assertion_turn_no),
                suppression_reason="",
            )
            if not any(item.value == clue.value for item in active_clues):
                active_clues.append(clue)
                active_lookup.setdefault(
                    booking.replacement_value, ("biomarker", current_turn_no)
                )

        # 2) Directly mentioned clues of the current turn (excluding redacted/rejected spans).
        for mention in current_effective:
            if not any(item.value == mention.canonical_value for item in active_clues):
                _add_direct(mention, current_turn_no, PROVENANCE_DIRECT_MENTION)

        # 3) Coref projections over the post-correction effective history.
        char_map = build_normalized_char_map(current_raw_query)
        for trigger, target_category in COREF_TRIGGERS:
            pos = char_map.normalized_text.find(trigger)
            if pos == -1:
                continue
            raw_start, raw_end = char_map.project_span(pos, pos + len(trigger))
            if _mention_in_span(
                EntityMention(target_category, "", "", raw_start, raw_end),
                current_redactions,
            ):
                continue
            # A corrected lab stays blocked for anaphora only when nothing independently
            # reaffirmed it after the correction; post-correction reaffirmations remain usable.
            blocked_coref_values = frozenset(
                value
                for (_assert_turn, value), booking in corrected_targets.items()
                if not direct_index.get(("biomarker", value), {}).get("reaffirm_turns")
            )
            values, src_turn = self._find_antecedent_effective(
                effective_by_turn=effective_by_turn,
                history=history,
                current_turn_no=current_turn_no,
                category=target_category,
                default_protocol_id=default_protocol_id,
                blocked_values=blocked_coref_values if target_category == "biomarker" else frozenset(),
            )
            for value in values:
                if any(item.value == value for item in active_clues):
                    continue
                entry = direct_index.get((target_category, value))
                # If the only surviving anchor is a post-correction reaffirmation, ground the
                # clue on that turn rather than the tainted original assertion.
                tainted_turns = entry.get("tainted_turns", set()) if entry else set()
                reaffirm_turns = tuple(
                    turn
                    for turn in (entry.get("reaffirm_turns", set()) if entry else set())
                    if turn not in tainted_turns
                )
                corrected_value = any(
                    booking.target_value == value for booking in ledger
                )
                anchor_turn = min(reaffirm_turns) if (corrected_value and reaffirm_turns) else src_turn
                grounds = reaffirm_turns if (corrected_value and reaffirm_turns) else (src_turn,)
                active_clues.append(
                    ContextClue(
                        value=value,
                        category=target_category,
                        status=CLUE_STATUS_ACTIVE,
                        provenance=PROVENANCE_COREF_PROJECTION,
                        source_turn_no=anchor_turn,
                        assertion_turn_no=(
                            anchor_turn if (corrected_value and reaffirm_turns)
                            else (entry["first_turn"] if entry else src_turn)
                        ),
                        reaffirmed_turn_nos=reaffirm_turns,
                        basis_turn_nos=tuple(dict.fromkeys((*grounds, current_turn_no))),
                    )
                )
                active_lookup.setdefault(value, (target_category, anchor_turn))

        # 4) Accepted corrections always suppress the original assertion even when no
        # follow-up pronoun referenced it, so every receipt shows the full adjudication trail.
        # On re-correction, only the latest booking per original assertion is reported.
        latest_booking_by_assertion: dict[tuple[int, str], CorrectionBooking] = {}
        for booking in ledger:
            latest_booking_by_assertion[
                (booking.assertion_turn_no, booking.target_value)
            ] = booking
        for booking in latest_booking_by_assertion.values():
            entry = direct_index.get(("biomarker", booking.target_value), {})
            tainted_turns = entry.get("tainted_turns", set())
            reaffirm_turns = tuple(
                turn
                for turn in entry.get("reaffirm_turns", set())
                if turn not in tainted_turns
            )
            if any(
                clue.value == booking.target_value
                and clue.assertion_turn_no == booking.assertion_turn_no
                and clue.status == CLUE_STATUS_SUPPRESSED
                for clue in suppressed_clues
            ):
                continue
            suppressed_clues.append(
                ContextClue(
                    value=booking.target_value,
                    category="biomarker",
                    status=CLUE_STATUS_SUPPRESSED,
                    provenance=PROVENANCE_DIRECT_MENTION,
                    source_turn_no=booking.assertion_turn_no,
                    assertion_turn_no=booking.assertion_turn_no,
                    reaffirmed_turn_nos=reaffirm_turns,
                    basis_turn_nos=(booking.assertion_turn_no, booking.booked_turn_no),
                    suppression_reason=(
                        f"CORRECTED_AT_TURN_{booking.booked_turn_no}:"
                        f"{booking.target_value}->{booking.replacement_value}"
                    ),
                )
            )

        return (
            tuple(active_clues),
            tuple(suppressed_clues),
            active_lookup,
            current_effective,
        )

    @staticmethod
    def _find_antecedent_effective(
        effective_by_turn: dict[int, tuple[EntityMention, ...]],
        history: Sequence[DialogTurnRecord],
        current_turn_no: int,
        category: str,
        default_protocol_id: str,
        blocked_values: frozenset[str] = frozenset(),
    ) -> tuple[tuple[str, ...], int]:
        for turn_no in sorted(effective_by_turn, reverse=True):
            if turn_no == current_turn_no:
                continue
            values = tuple(
                dict.fromkeys(
                    mention.canonical_value
                    for mention in effective_by_turn[turn_no]
                    if mention.category == category
                    and mention.canonical_value not in blocked_values
                    and mention.canonical_value not in NON_LAB_TERMS
                )
            )
            if values:
                return values, turn_no
        if category == "protocol" and default_protocol_id:
            return (default_protocol_id,), 0
        return (), 0

    # -------------------------------------------------------------------- entry
    def resolve_turn(
        self,
        session_id: str,
        raw_query: str,
        asked_at_utc: str,
        default_protocol_id: str = "",
    ) -> ResolvedDialogQuery:
        lock = self._lock_for(session_id)
        with lock:
            history = self._sessions.setdefault(session_id, [])
            turn_no = self._turn_counters.get(session_id, 0) + 1
            self._turn_counters[session_id] = turn_no
            token_spans = tokenize_with_offsets(raw_query, include_cjk_bigrams=True)
            mentions = self.extract_mentions(raw_query)

            bookings, rejections, directive_spans = self._parse_correction_directives(
                raw_query=raw_query,
                history=history,
                booked_turn_no=turn_no,
            )
            rejected_spans = tuple(
                (item.start, item.end) for item in rejections
            )
            current_redactions = _merge_spans([*directive_spans])

            (
                active_clues,
                suppressed_clues,
                _active_lookup,
                current_effective,
            ) = self._adjudicate(
                session_id=session_id,
                history=history,
                current_turn_no=turn_no,
                current_raw_query=raw_query,
                current_mentions=mentions,
                current_redactions=current_redactions,
                new_bookings=bookings,
                rejected_directive_spans=rejected_spans,
                default_protocol_id=default_protocol_id,
            )

            # Coref resolutions reported on the receipt (effective-view based).
            resolutions: list[CorefResolution] = []
            char_map = build_normalized_char_map(raw_query)

            # Correction replacements are effective mentions of their booking turn, so later
            # anaphoric follow-ups can resolve to the corrected lab. Retired replacements from
            # a subsequent re-correction are excluded.
            ledger_bookings = (
                *self._correction_ledgers.get(session_id, ()),
                *bookings,
            )
            chains: dict[tuple[int, str], list] = {}
            retired_replacements: set[str] = set()
            for booking in ledger_bookings:
                chain = chains.setdefault(
                    (booking.assertion_turn_no, booking.target_value), []
                )
                if chain:
                    retired_replacements.add(chain[-1].replacement_value)
                chain.append(booking)
            synthetic_replacements: dict[int, list[EntityMention]] = {}
            for booking in ledger_bookings:
                if booking.replacement_value in retired_replacements:
                    continue
                synthetic_replacements.setdefault(booking.booked_turn_no, []).append(
                    EntityMention(
                        category="biomarker",
                        canonical_value=booking.replacement_value,
                        raw_text=booking.replacement_raw_text,
                        start=booking.directive_start,
                        end=booking.directive_end,
                    )
                )
            effective_by_turn: dict[int, tuple[EntityMention, ...]] = {}
            for record in history:
                merged = list(self._effective_mentions_for(record, record.redaction_spans))
                present = {(m.category, m.canonical_value) for m in merged}
                for synth in synthetic_replacements.get(record.turn_no, ()):
                    if (synth.category, synth.canonical_value) not in present:
                        merged.append(synth)
                effective_by_turn[record.turn_no] = tuple(merged)
            effective_by_turn[turn_no] = current_effective
            all_bookings = ledger_bookings
            # Corrected labs remain resolvable only when independently reaffirmed after the
            # correction; otherwise they are blocked to prevent pre-/post-correction mixing.
            post_correction_reaffirmed: set[str] = set()
            for booking in all_bookings:
                for record in history:
                    if record.turn_no <= booking.booked_turn_no:
                        continue
                    if any(
                        mention.category == "biomarker"
                        and mention.canonical_value == booking.target_value
                        for mention in effective_by_turn[record.turn_no]
                    ):
                        post_correction_reaffirmed.add(booking.target_value)
            blocked_values = frozenset(
                booking.target_value
                for booking in all_bookings
                if booking.target_value not in post_correction_reaffirmed
            )
            for trigger, target_category in COREF_TRIGGERS:
                pos = char_map.normalized_text.find(trigger)
                if pos == -1:
                    continue
                raw_start, raw_end = char_map.project_span(pos, pos + len(trigger))
                resolved_vals, src_turn = self._find_antecedent_effective(
                    effective_by_turn=effective_by_turn,
                    history=history,
                    current_turn_no=turn_no,
                    category=target_category,
                    default_protocol_id=default_protocol_id,
                    blocked_values=blocked_values if target_category == "biomarker" else frozenset(),
                )
                if resolved_vals:
                    resolutions.append(
                        CorefResolution(
                            pronoun_text=raw_text_slice(raw_query, raw_start, raw_end),
                            pronoun_start=raw_start,
                            pronoun_end=raw_end,
                            resolved_category=target_category,
                            resolved_values=resolved_vals,
                            source_turn_no=src_turn,
                        )
                    )

            # Only accepted corrections mutate the session ledger. Rejected ones keep the old version.
            if bookings:
                self._correction_ledgers.setdefault(session_id, []).extend(bookings)
                for record in history:
                    self._apply_corrections_to_history(record, bookings)

            # Adjudication already attached correction replacements to this turn's effective
            # mentions so later anaphoric follow-ups resolve to the corrected lab.
            rewritten_base = _redact_spans(raw_query.strip(), current_redactions)
            active_terms = tuple(dict.fromkeys(clue.value for clue in active_clues))
            if active_terms:
                provenance_suffix = " ; ".join(
                    f"{clue.value}[依据轮次:{','.join(str(t) for t in clue.basis_turn_nos)}/{clue.provenance}]"
                    for clue in active_clues
                )
                rewritten = f"{rewritten_base} [指代消解上下文: {provenance_suffix}]"
            else:
                rewritten = rewritten_base

            record = DialogTurnRecord(
                turn_no=turn_no,
                asked_at_utc=asked_at_utc,
                raw_query=raw_query,
                mentions=mentions,
                effective_mentions=current_effective,
                redaction_spans=current_redactions,
            )
            history.append(record)
            # Bound the retained window without deleting entries mid-concurrency: the session
            # RLock serializes resolve_turn, and trimming only after append keeps every turn.
            if len(history) > self.max_history_turns:
                del history[: len(history) - self.max_history_turns]

            return ResolvedDialogQuery(
                session_id=session_id,
                turn_no=turn_no,
                raw_query=raw_query,
                rewritten_query=rewritten,
                token_spans=token_spans,
                mentions=mentions,
                resolutions=tuple(resolutions),
                active_context_terms=active_terms,
                redaction_spans=current_redactions,
                active_context_clues=active_clues,
                suppressed_context_clues=suppressed_clues,
                correction_bookings=tuple(bookings),
                correction_rejections=tuple(rejections),
            )

    def _apply_corrections_to_history(
        self,
        record: DialogTurnRecord,
        bookings: Sequence[CorrectionBooking],
    ) -> None:
        """Redact superseded biomarker mentions on the originating historical turn."""
        spans: list[tuple[int, int]] = list(record.redaction_spans)
        for booking in bookings:
            if booking.assertion_turn_no != record.turn_no:
                continue
            for mention in record.mentions:
                if (
                    mention.category == "biomarker"
                    and mention.canonical_value == booking.target_value
                    and (mention.start, mention.end) not in spans
                ):
                    spans.append((mention.start, mention.end))
        if spans == list(record.redaction_spans):
            return
        merged = _merge_spans(spans)
        effective = tuple(
            mention for mention in record.mentions if not _mention_in_span(mention, merged)
        )
        object.__setattr__(record, "redaction_spans", merged)
        object.__setattr__(record, "effective_mentions", effective)

    def get_history(self, session_id: str) -> tuple[DialogTurnRecord, ...]:
        return tuple(self._sessions.get(session_id, ()))

    def get_correction_ledger(self, session_id: str) -> tuple[CorrectionBooking, ...]:
        return tuple(self._correction_ledgers.get(session_id, ()))

    def clear_session(self, session_id: str) -> None:
        lock = self._lock_for(session_id)
        with lock:
            self._sessions.pop(session_id, None)
            self._turn_counters.pop(session_id, None)
            self._correction_ledgers.pop(session_id, None)
