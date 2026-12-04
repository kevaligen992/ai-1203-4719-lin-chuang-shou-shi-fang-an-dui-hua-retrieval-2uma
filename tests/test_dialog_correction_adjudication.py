from __future__ import annotations

import threading
import unittest

from clinical_trial_rag.dialog_coref_tracker import (
    CLUE_STATUS_ACTIVE,
    CLUE_STATUS_SUPPRESSED,
    DialogCorefTrackerService,
    PROVENANCE_CORRECTION_REPLACEMENT,
    PROVENANCE_COREF_PROJECTION,
    PROVENANCE_DIRECT_MENTION,
)
from clinical_trial_rag.dialog_coref_tracker.contracts import (
    REJECT_REASON_REPLACEMENT_UNKNOWN,
    REJECT_REASON_SAME_LAB,
    REJECT_REASON_TARGET_NOT_FOUND,
    REJECT_REASON_TARGET_TURN_OUT_OF_RANGE,
)


class TestDialogCorrectionAdjudication(unittest.TestCase):
    def setUp(self) -> None:
        self.tracker = DialogCorefTrackerService(max_history_turns=6)

    def test_accepted_correction_replaces_lab_and_suppresses_original(self) -> None:
        self.tracker.resolve_turn(
            "SES-01",
            "ONCO-2026-III 入组时肾功能 eGFR 和总胆红素（μmol/L）的筛选阈值是多少？",
            "2026-11-10T06:00:00Z",
            "ONCO-2026-III",
        )
        corrected = self.tracker.resolve_turn(
            "SES-01",
            "更正：第1轮的总胆红素录错了，应为 ALT/AST。这项指标的阈值？",
            "2026-11-16T01:30:00Z",
            "ONCO-2026-III",
        )
        self.assertEqual(len(corrected.correction_bookings), 1)
        booking = corrected.correction_bookings[0]
        self.assertEqual(booking.target_value, "总胆红素")
        self.assertEqual(booking.replacement_value, "ALT/AST")
        self.assertEqual(booking.assertion_turn_no, 1)
        self.assertEqual(booking.booked_turn_no, 2)
        active_values = {clue.value for clue in corrected.active_context_clues}
        self.assertIn("ALT/AST", active_values)
        self.assertNotIn("总胆红素", active_values)
        self.assertNotIn("μmol/L", active_values)
        suppressed = {clue.value: clue for clue in corrected.suppressed_context_clues}
        self.assertIn("总胆红素", suppressed)
        self.assertEqual(suppressed["总胆红素"].status, CLUE_STATUS_SUPPRESSED)
        self.assertIn("CORRECTED_AT_TURN_2", suppressed["总胆红素"].suppression_reason)
        # The correction directive itself is redacted from the retrieval-facing query.
        self.assertNotIn("总胆红素", corrected.rewritten_query)
        self.assertIn("ALT/AST", corrected.rewritten_query)
        # The replacement clue carries both the correction turn and the original assertion turn.
        replacement_clue = next(
            clue for clue in corrected.active_context_clues if clue.value == "ALT/AST"
        )
        self.assertEqual(replacement_clue.provenance, PROVENANCE_CORRECTION_REPLACEMENT)
        self.assertEqual(replacement_clue.basis_turn_nos, (2, 1))

    def test_later_followup_uses_only_corrected_lab_with_turn_grounding(self) -> None:
        self.tracker.resolve_turn(
            "SES-02", "eGFR 和总胆红素的筛选阈值是多少？", "t1"
        )
        self.tracker.resolve_turn(
            "SES-02", "更正：第1轮的总胆红素录错了，应为 ALT/AST。", "t2"
        )
        followup = self.tracker.resolve_turn(
            "SES-02", "上述指标在最新伦理修订后的要求。", "t3"
        )
        # The follow-up pronoun must never resolve back to the superseded lab.
        for resolution in followup.resolutions:
            self.assertNotIn("总胆红素", resolution.resolved_values)
        active_values = {clue.value for clue in followup.active_context_clues}
        self.assertIn("ALT/AST", active_values)
        self.assertNotIn("总胆红素", active_values)
        self.assertEqual(followup.active_context_terms, ("ALT/AST",))
        for clue in followup.active_context_clues:
            self.assertTrue(clue.basis_turn_nos)
            self.assertNotIn(1, clue.basis_turn_nos) if clue.value == "ALT/AST" else None
        # The suppressed original remains visible on the receipt with the correction basis.
        suppressed_values = {clue.value for clue in followup.suppressed_context_clues}
        self.assertIn("总胆红素", suppressed_values)

    def test_correction_and_followup_in_same_turn_never_mix_labs(self) -> None:
        self.tracker.resolve_turn("SES-03", "总胆红素和 eGFR 的筛选阈值是多少？", "t1")
        merged = self.tracker.resolve_turn(
            "SES-03",
            "前文总胆红素应为 ALT/AST；这项指标和 eGFR 分别怎么要求？",
            "t2",
        )
        active_values = {clue.value for clue in merged.active_context_clues}
        self.assertEqual(active_values, {"ALT/AST", "eGFR"})
        self.assertNotIn("总胆红素", merged.active_context_terms)
        self.assertEqual(
            {clue.value for clue in merged.suppressed_context_clues},
            {"总胆红素"},
        )
        # One receipt, one coherent post-correction lab set.
        for clue in merged.active_context_clues:
            self.assertEqual(clue.status, CLUE_STATUS_ACTIVE)
        self.assertEqual(len(merged.correction_bookings), 1)

    def test_failed_correction_keeps_old_version_and_dialog_continues(self) -> None:
        self.tracker.resolve_turn("SES-04", "eGFR 和总胆红素的阈值？", "t1")
        rejected_turn = self.tracker.resolve_turn(
            "SES-04",
            "更正：第1轮的总胆红素录错了，应为 天气预报。上述指标？",
            "t2",
        )
        self.assertEqual(len(rejected_turn.correction_bookings), 0)
        self.assertEqual(len(rejected_turn.correction_rejections), 1)
        rejection = rejected_turn.correction_rejections[0]
        self.assertEqual(rejection.reason_code, REJECT_REASON_REPLACEMENT_UNKNOWN)
        self.assertEqual(rejection.target_value, "总胆红素")
        # No state mutation: the session correction ledger stays empty.
        self.assertEqual(self.tracker.get_correction_ledger("SES-04"), ())
        # Old lab remains usable and follow-up keeps working along the original dialog.
        self.assertIn("总胆红素", rejected_turn.active_context_terms)
        followup = self.tracker.resolve_turn(
            "SES-04", "上述指标在 3.0 版本怎么要求？", "t3"
        )
        self.assertIn("总胆红素", followup.active_context_terms)
        self.assertEqual(followup.suppressed_context_clues, ())

    def test_rejection_reasons_cover_range_unknown_target_and_same_lab(self) -> None:
        out_of_range = self.tracker.resolve_turn(
            "SES-RANGE", "更正：第9轮的 eGFR 录错了，应为 LVEF。", "t1"
        )
        self.assertEqual(
            out_of_range.correction_rejections[0].reason_code,
            REJECT_REASON_TARGET_TURN_OUT_OF_RANGE,
        )
        self.assertEqual(self.tracker.get_correction_ledger("SES-RANGE"), ())

        unknown_target = self.tracker.resolve_turn(
            "SES-UNKNOWN", "前文 天气预报 录错了，应为 LVEF。", "t1"
        )
        self.assertEqual(
            unknown_target.correction_rejections[0].reason_code,
            REJECT_REASON_TARGET_NOT_FOUND,
        )

        self.tracker.resolve_turn("SES-SAME", "eGFR 阈值？", "t1")
        same_lab = self.tracker.resolve_turn(
            "SES-SAME", "更正：第1轮的 eGFR 录错了，应为 肌酐清除率。上述指标？", "t2"
        )
        self.assertEqual(
            same_lab.correction_rejections[0].reason_code,
            REJECT_REASON_SAME_LAB,
        )
        self.assertIn("eGFR", same_lab.active_context_terms)

    def test_independent_post_correction_reaffirmation_survives(self) -> None:
        # Whole-turn deactivation would lose this independently re-confirmed lab item;
        # the system must keep it while still suppressing the tainted original assertion.
        self.tracker.resolve_turn("SES-05", "总胆红素阈值？", "t1")
        self.tracker.resolve_turn(
            "SES-05", "更正：第1轮的总胆红素录错了，应为 ALT/AST。", "t2"
        )
        reaffirmed = self.tracker.resolve_turn(
            "SES-05", "再补问一句，总胆红素的上限具体是多少？", "t3"
        )
        active = {clue.value: clue for clue in reaffirmed.active_context_clues}
        self.assertIn("总胆红素", active)
        self.assertEqual(active["总胆红素"].provenance, PROVENANCE_DIRECT_MENTION)
        self.assertEqual(active["总胆红素"].assertion_turn_no, 3)
        self.assertEqual(active["总胆红素"].basis_turn_nos, (3,))
        # The original tainted assertion remains separately recorded as suppressed.
        suppressed = {clue.value: clue for clue in reaffirmed.suppressed_context_clues}
        self.assertIn("总胆红素", suppressed)
        self.assertEqual(suppressed["总胆红素"].assertion_turn_no, 1)
        # A later pronoun now resolves to the reaffirmed lab, not the corrected replacement.
        followup = self.tracker.resolve_turn("SES-05", "上述指标现在的要求？", "t4")
        self.assertEqual(
            followup.resolutions[0].resolved_values, ("总胆红素",)
        )
        self.assertEqual(followup.resolutions[0].source_turn_no, 3)

    def test_re_correction_supersedes_earlier_booking(self) -> None:
        self.tracker.resolve_turn("SES-06", "总胆红素阈值？", "t1")
        self.tracker.resolve_turn(
            "SES-06", "更正：第1轮的总胆红素录错了，应为 ALT/AST。", "t2"
        )
        again = self.tracker.resolve_turn(
            "SES-06", "更正：第1轮的总胆红素录错了，应为 LVEF。上述指标？", "t3"
        )
        active_values = {clue.value for clue in again.active_context_clues}
        self.assertIn("LVEF", active_values)
        self.assertNotIn("ALT/AST", active_values)
        self.assertNotIn("总胆红素", active_values)
        ledger = self.tracker.get_correction_ledger("SES-06")
        self.assertEqual([b.replacement_value for b in ledger], ["ALT/AST", "LVEF"])
        self.assertEqual(
            again.suppressed_context_clues[0].suppression_reason,
            "CORRECTED_AT_TURN_3:总胆红素->LVEF",
        )

    def test_unnumbered_correction_targets_most_recent_assertion(self) -> None:
        self.tracker.resolve_turn("SES-07", "eGFR 阈值？", "t1")
        self.tracker.resolve_turn("SES-07", "总胆红素阈值？", "t2")
        corrected = self.tracker.resolve_turn(
            "SES-07", "前文总胆红素录错了，改为 ALT/AST。", "t3"
        )
        booking = corrected.correction_bookings[0]
        self.assertEqual(booking.target_value, "总胆红素")
        self.assertEqual(booking.assertion_turn_no, 2)
        self.assertEqual(booking.target_turn_no, 0)

    def test_history_window_truncation_keeps_ledger_consistent(self) -> None:
        tracker = DialogCorefTrackerService(max_history_turns=3)
        for idx in range(5):
            tracker.resolve_turn("SES-WIN", f"第{idx + 1}轮询问 eGFR 标准", f"t{idx + 1}")
        # Turns 1-3 aged out; the most recent eGFR assertion (turn 5) is still addressable.
        corrected = tracker.resolve_turn(
            "SES-WIN", "前文 eGFR 应为 LVEF。上述指标？", "t6"
        )
        self.assertEqual(corrected.correction_bookings[0].assertion_turn_no, 5)
        self.assertEqual(
            [record.turn_no for record in tracker.get_history("SES-WIN")],
            [4, 5, 6],
        )
        # The corrected replacement is active and grounded on the booking turn; the tainted
        # turn-5 eGFR assertion is separately suppressed on the same receipt.
        self.assertIn("LVEF", corrected.active_context_terms)
        self.assertEqual(
            {clue.value for clue in corrected.suppressed_context_clues},
            {"eGFR"},
        )

        # A correction targeting an aged-out turn is rejected and the dialog stays usable.
        stale = tracker.resolve_turn(
            "SES-WIN", "更正：第1轮的 eGFR 录错了，应为 LVEF。", "t7"
        )
        self.assertEqual(len(stale.correction_bookings), 0)
        self.assertTrue(stale.correction_rejections)

    def test_concurrent_turns_for_one_session_are_serialized(self) -> None:
        tracker = DialogCorefTrackerService(max_history_turns=64)
        errors: list[Exception] = []

        def worker(turn_text: str) -> None:
            try:
                tracker.resolve_turn("SES-CONC", turn_text, "t")
            except Exception as exc:  # pragma: no cover - concurrency guard
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(f"第{i}轮 eGFR 与总胆红素问题",))
            for i in range(12)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        turn_numbers = [record.turn_no for record in tracker.get_history("SES-CONC")]
        self.assertEqual(turn_numbers, list(range(1, 13)))

    def test_every_active_clue_carries_turn_level_basis(self) -> None:
        self.tracker.resolve_turn(
            "SES-08", "ONCO-2026-III 的 eGFR 阈值？", "t1", "ONCO-2026-III"
        )
        turn = self.tracker.resolve_turn(
            "SES-08", "更正：第1轮的 eGFR 录错了，应为 LVEF。该方案这项指标怎么要求？", "t2",
            "ONCO-2026-III",
        )
        self.assertTrue(turn.active_context_clues)
        for clue in turn.active_context_clues:
            self.assertIsInstance(clue.basis_turn_nos, tuple)
            self.assertTrue(clue.basis_turn_nos)
            self.assertIn(clue.provenance, {
                PROVENANCE_DIRECT_MENTION,
                PROVENANCE_COREF_PROJECTION,
                PROVENANCE_CORRECTION_REPLACEMENT,
            })
        # Protocol coref still works independently of biomarker corrections.
        protocol_values = {
            clue.value
            for clue in turn.active_context_clues
            if clue.category == "protocol"
        }
        self.assertIn("ONCO-2026-III", protocol_values)


if __name__ == "__main__":
    unittest.main()
