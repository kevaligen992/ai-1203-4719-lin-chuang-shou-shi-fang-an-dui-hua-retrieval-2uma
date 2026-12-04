from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# TRAP-61: correction adjudication provenance vocabulary.
PROVENANCE_DIRECT_MENTION = "DIRECT_MENTION"
PROVENANCE_COREF_PROJECTION = "COREF_PROJECTION"
PROVENANCE_CORRECTION_REPLACEMENT = "CORRECTION_REPLACEMENT"

CLUE_STATUS_ACTIVE = "ACTIVE"
CLUE_STATUS_SUPPRESSED = "SUPPRESSED"
CLUE_STATUS_REJECTED = "REJECTED"

# Correction booking rejected without mutating any prior state (old version retained).
REJECT_REASON_TARGET_NOT_FOUND = "CORRECTION_TARGET_NOT_FOUND"
REJECT_REASON_TARGET_TURN_OUT_OF_RANGE = "CORRECTION_TARGET_TURN_OUT_OF_RANGE"
REJECT_REASON_REPLACEMENT_UNKNOWN = "CORRECTION_REPLACEMENT_UNKNOWN_LAB"
REJECT_REASON_SAME_LAB = "CORRECTION_TARGET_EQUALS_REPLACEMENT"
REJECT_REASON_MISSING_REPLACEMENT = "CORRECTION_MISSING_REPLACEMENT"


@dataclass(frozen=True)
class TokenSpan:
    token: str
    normalized_token: str
    start: int
    end: int
    raw_slice: str
    kind: str

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError(f"Invalid half-open offset [{self.start}, {self.end})")

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "normalized_token": self.normalized_token,
            "start": self.start,
            "end": self.end,
            "raw_slice": self.raw_slice,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class NormalizedCharMap:
    raw_text: str
    normalized_text: str
    norm_to_raw_start: tuple[int, ...]
    norm_to_raw_end: tuple[int, ...]

    def project_span(self, norm_start: int, norm_end: int) -> tuple[int, int]:
        if norm_start < 0 or norm_end <= norm_start or norm_end > len(self.normalized_text):
            raise ValueError(f"Normalized span [{norm_start}, {norm_end}) out of bounds")
        raw_start = self.norm_to_raw_start[norm_start]
        raw_end = self.norm_to_raw_end[norm_end - 1]
        return raw_start, raw_end

    def slice_raw(self, norm_start: int, norm_end: int) -> str:
        raw_start, raw_end = self.project_span(norm_start, norm_end)
        return self.raw_text[raw_start:raw_end]


@dataclass(frozen=True)
class EntityMention:
    category: str
    canonical_value: str
    raw_text: str
    start: int
    end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "canonical_value": self.canonical_value,
            "raw_text": self.raw_text,
            "start": self.start,
            "end": self.end,
        }


@dataclass(frozen=True)
class CorefResolution:
    pronoun_text: str
    pronoun_start: int
    pronoun_end: int
    resolved_category: str
    resolved_values: tuple[str, ...]
    source_turn_no: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pronoun_text": self.pronoun_text,
            "pronoun_start": self.pronoun_start,
            "pronoun_end": self.pronoun_end,
            "resolved_category": self.resolved_category,
            "resolved_values": list(self.resolved_values),
            "source_turn_no": self.source_turn_no,
        }


@dataclass(frozen=True)
class CorrectionRejection:
    """A correction directive that failed validation and was never booked (old state retained)."""

    raw_text: str
    start: int
    end: int
    target_value: str
    replacement_value: str
    target_turn_no: int
    reason_code: str
    reason_message: str
    booked_turn_no: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_text": self.raw_text,
            "start": self.start,
            "end": self.end,
            "target_value": self.target_value,
            "replacement_value": self.replacement_value,
            "target_turn_no": self.target_turn_no,
            "reason_code": self.reason_code,
            "reason_message": self.reason_message,
            "booked_turn_no": self.booked_turn_no,
        }


@dataclass(frozen=True)
class CorrectionBooking:
    """An accepted correction that supersedes one prior biomarker assertion for this session."""

    target_value: str
    replacement_value: str
    target_turn_no: int
    assertion_turn_no: int
    booked_turn_no: int
    target_raw_text: str
    replacement_raw_text: str
    directive_raw_text: str
    directive_start: int
    directive_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_value": self.target_value,
            "replacement_value": self.replacement_value,
            "target_turn_no": self.target_turn_no,
            "assertion_turn_no": self.assertion_turn_no,
            "booked_turn_no": self.booked_turn_no,
            "target_raw_text": self.target_raw_text,
            "replacement_raw_text": self.replacement_raw_text,
            "directive_raw_text": self.directive_raw_text,
            "directive_start": self.directive_start,
            "directive_end": self.directive_end,
        }


@dataclass(frozen=True)
class ContextClue:
    """One contextual retrieval clue with the exact dialog turns its validity is grounded on."""

    value: str
    category: str
    status: str
    provenance: str
    source_turn_no: int
    assertion_turn_no: int
    reaffirmed_turn_nos: tuple[int, ...]
    basis_turn_nos: tuple[int, ...]
    suppression_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "category": self.category,
            "status": self.status,
            "provenance": self.provenance,
            "source_turn_no": self.source_turn_no,
            "assertion_turn_no": self.assertion_turn_no,
            "reaffirmed_turn_nos": list(self.reaffirmed_turn_nos),
            "basis_turn_nos": list(self.basis_turn_nos),
            "suppression_reason": self.suppression_reason,
        }


@dataclass(frozen=True)
class DialogTurnRecord:
    turn_no: int
    asked_at_utc: str
    raw_query: str
    mentions: tuple[EntityMention, ...] = field(default_factory=tuple)
    # Effective mentions after correction redaction/supersession; falls back to raw mentions
    # for turns recorded before any correction machinery ran (backward compatible).
    effective_mentions: tuple[EntityMention, ...] = field(default_factory=tuple)
    redaction_spans: tuple[tuple[int, int], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_no": self.turn_no,
            "asked_at_utc": self.asked_at_utc,
            "raw_query": self.raw_query,
            "mentions": [item.to_dict() for item in self.mentions],
            "effective_mentions": [item.to_dict() for item in self.effective_mentions],
            "redaction_spans": [list(span) for span in self.redaction_spans],
        }


@dataclass(frozen=True)
class ResolvedDialogQuery:
    session_id: str
    turn_no: int
    raw_query: str
    rewritten_query: str
    token_spans: tuple[TokenSpan, ...]
    mentions: tuple[EntityMention, ...]
    resolutions: tuple[CorefResolution, ...]
    active_context_terms: tuple[str, ...]
    redaction_spans: tuple[tuple[int, int], ...] = field(default_factory=tuple)
    active_context_clues: tuple[ContextClue, ...] = field(default_factory=tuple)
    suppressed_context_clues: tuple[ContextClue, ...] = field(default_factory=tuple)
    correction_bookings: tuple[CorrectionBooking, ...] = field(default_factory=tuple)
    correction_rejections: tuple[CorrectionRejection, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turn_no": self.turn_no,
            "raw_query": self.raw_query,
            "rewritten_query": self.rewritten_query,
            "token_count": len(self.token_spans),
            "mentions": [item.to_dict() for item in self.mentions],
            "resolutions": [item.to_dict() for item in self.resolutions],
            "active_context_terms": list(self.active_context_terms),
            "redaction_spans": [list(span) for span in self.redaction_spans],
            "active_context_clues": [item.to_dict() for item in self.active_context_clues],
            "suppressed_context_clues": [item.to_dict() for item in self.suppressed_context_clues],
            "correction_bookings": [item.to_dict() for item in self.correction_bookings],
            "correction_rejections": [item.to_dict() for item in self.correction_rejections],
        }
