from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from clinical_trial_rag.config import load_runtime_config
from clinical_trial_rag.pipeline import ClinicalTrialRagPipeline

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"


class TestCorrectionE2EWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name) / "data"
        self.config = load_runtime_config(data_dir=self.data_dir, config_dir=CONFIG_DIR)
        self.pipeline = ClinicalTrialRagPipeline(self.config)
        self.pipeline.load_sample_directory(SAMPLE_DIR)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _ask(self, session_id: str, query: str, asked_at: str) -> dict:
        return self.pipeline.ask_turn(
            session_id=session_id,
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin_01",
            query=query,
            asked_at=asked_at,
        )

    def test_correction_redirects_retrieval_and_receipt_carries_turn_basis(self) -> None:
        self._ask(
            "SES-E2E-C",
            "ONCO-2026-III 入组时肾功能 eGFR 和总胆红素（μmol/L）的筛选阈值是多少？",
            "2026-11-10T14:00:00+08:00",
        )
        corrected = self._ask(
            "SES-E2E-C",
            "更正：第1轮的总胆红素录错了，应为 ALT/AST。这项指标和 eGFR 的筛选阈值？",
            "2026-11-16T10:00:00+08:00",
        )
        self.assertEqual(corrected["brief"]["decision_code"], "GROUNDED_BRIEF_READY")

        # Retrieval must use the corrected lab and never the superseded one.
        matched_terms = {
            term
            for hit in corrected["retrieval"]["hits"]
            for term in hit["matched_terms"]
        }
        self.assertIn("alt/ast", matched_terms)
        self.assertFalse(any("胆红素" in term for term in matched_terms))

        active_values = {
            clue["value"] for clue in corrected["brief"]["active_context_clues"]
        }
        self.assertIn("ALT/AST", active_values)
        self.assertNotIn("总胆红素", active_values)
        suppressed = corrected["brief"]["suppressed_context_clues"]
        self.assertEqual(len(suppressed), 1)
        self.assertEqual(suppressed[0]["value"], "总胆红素")
        self.assertEqual(suppressed[0]["assertion_turn_no"], 1)
        self.assertIn("CORRECTED_AT_TURN_2", suppressed[0]["suppression_reason"])
        # Every adopted clue declares the dialog turns it is grounded on.
        for clue in corrected["brief"]["active_context_clues"]:
            self.assertTrue(clue["basis_turn_nos"])
        self.assertIn("[更正入账]", corrected["brief"]["answer_summary"])
        self.assertIn("[停用线索]", corrected["brief"]["answer_summary"])

        # The follow-up turn inherits the corrected context without re-stating the correction.
        followup = self._ask(
            "SES-E2E-C",
            "上述指标在最新伦理修订后的肾功能与肝功能实验室基线阈值要求。",
            "2026-11-16T10:10:00+08:00",
        )
        self.assertEqual(followup["brief"]["decision_code"], "GROUNDED_BRIEF_READY")
        followup_terms = {
            term
            for hit in followup["retrieval"]["hits"]
            for term in hit["matched_terms"]
        }
        self.assertIn("alt/ast", followup_terms)
        self.assertFalse(any("胆红素" in term for term in followup_terms))
        resolved_values = followup["resolved_query"]["resolutions"][0]["resolved_values"]
        self.assertIn("ALT/AST", resolved_values)
        self.assertNotIn("总胆红素", resolved_values)

    def test_failed_correction_retains_old_version_and_continues_dialog(self) -> None:
        self._ask("SES-E2E-F", "eGFR 和总胆红素的筛选阈值是多少？", "2026-11-16T11:00:00+08:00")
        rejected = self._ask(
            "SES-E2E-F",
            "更正：第1轮的总胆红素录错了，应为 天气预报。上述指标？",
            "2026-11-16T11:05:00+08:00",
        )
        self.assertEqual(len(rejected["brief"]["correction_bookings"]), 0)
        self.assertEqual(len(rejected["brief"]["correction_rejections"]), 1)
        self.assertEqual(
            rejected["brief"]["correction_rejections"][0]["reason_code"],
            "CORRECTION_REPLACEMENT_UNKNOWN_LAB",
        )
        # Old labs remain available on the same receipt.
        active_values = {
            clue["value"] for clue in rejected["brief"]["active_context_clues"]
        }
        self.assertIn("总胆红素", active_values)
        self.assertIn("eGFR", active_values)
        self.assertIn("[更正未入账]", rejected["brief"]["answer_summary"])

        followup = self._ask(
            "SES-E2E-F",
            "上述指标按现行版本怎么要求？",
            "2026-11-16T11:10:00+08:00",
        )
        followup_active = {
            clue["value"] for clue in followup["brief"]["active_context_clues"]
        }
        self.assertIn("总胆红素", followup_active)
        self.assertEqual(followup["brief"]["suppressed_context_clues"], [])

    def test_independent_reaffirmation_after_correction_is_preserved(self) -> None:
        self._ask("SES-E2E-R", "总胆红素的筛选阈值是多少？", "2026-11-16T12:00:00+08:00")
        self._ask(
            "SES-E2E-R",
            "更正：第1轮的总胆红素录错了，应为 ALT/AST。",
            "2026-11-16T12:05:00+08:00",
        )
        reaffirmed = self._ask(
            "SES-E2E-R",
            "再补问一句，总胆红素的上限具体是多少？",
            "2026-11-16T12:10:00+08:00",
        )
        active = {
            clue["value"]: clue for clue in reaffirmed["brief"]["active_context_clues"]
        }
        self.assertIn("总胆红素", active)
        # Grounded on the reaffirmation turn, not the tainted original assertion.
        self.assertEqual(active["总胆红素"]["assertion_turn_no"], 3)
        self.assertEqual(active["总胆红素"]["basis_turn_nos"], [3])
        suppressed = {
            clue["value"]: clue for clue in reaffirmed["brief"]["suppressed_context_clues"]
        }
        self.assertIn("总胆红素", suppressed)
        self.assertEqual(suppressed["总胆红素"]["assertion_turn_no"], 1)

    def test_adjudication_is_persisted_in_hash_chained_ledger(self) -> None:
        self._ask("SES-E2E-L", "eGFR 和总胆红素的阈值？", "2026-11-16T13:00:00+08:00")
        response = self._ask(
            "SES-E2E-L",
            "更正：第1轮的总胆红素录错了，应为 ALT/AST。这项指标？",
            "2026-11-16T13:05:00+08:00",
        )
        receipt = self.pipeline.ledger.get_receipt(response["receipt_id"])
        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.active_context_clues)
        self.assertEqual(len(receipt.suppressed_context_clues), 1)
        self.assertEqual(len(receipt.correction_bookings), 1)
        integrity = self.pipeline.ledger.verify_ledger_integrity()
        self.assertTrue(integrity.intact)

        with tempfile.TemporaryDirectory() as export_dir:
            export_path = Path(export_dir) / "ledger.json"
            self.pipeline.export_ledger(export_path)
            payload = json.loads(export_path.read_text(encoding="utf-8"))
            self.assertTrue(payload["integrity"]["intact"])
            exported = payload["receipts"][-1]
            self.assertTrue(exported["active_context_clues"])
            self.assertTrue(exported["suppressed_context_clues"])

    def test_replay_correction_sample_sessions(self) -> None:
        results = self.pipeline.replay_sample_sessions(
            SAMPLE_DIR / "crc_correction_sessions.json"
        )
        self.assertEqual(len(results), 9)
        correction_turn = next(
            item
            for item in results
            if item["brief"]["session_id"] == "SES-BJ01-CORRECTION-C"
            and item["brief"]["turn_no"] == 2
        )
        self.assertEqual(
            correction_turn["brief"]["correction_bookings"][0]["replacement_value"],
            "ALT/AST",
        )
        fail_turn = next(
            item
            for item in results
            if item["brief"]["session_id"] == "SES-BJ01-CORRECTION-FAIL-D"
            and item["brief"]["turn_no"] == 2
        )
        self.assertTrue(fail_turn["brief"]["correction_rejections"])
        self.assertEqual(fail_turn["brief"]["correction_bookings"], [])


if __name__ == "__main__":
    unittest.main()
