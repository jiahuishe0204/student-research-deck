import base64
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from p9_reviewed_recovery import (
    assemble_reviewed_p9, load_review, review_audit, snapshot_digest, verify_reviewed_transition,
)
from workflow_validation import P9_STORYLINE_OMITTED


class ReviewedP9Tests(unittest.TestCase):
    def setUp(self):
        self.task = "TASK-test"
        self.report = {"report_markdown": "Before [EV::TEST] neighbors"}
        self.page = {"page_id": "SL-01", "on_slide_text": ["Before"], "speaker_notes": "Before notes"}
        self.payload = {
            "report": self.report, "ppt": {"pages": [self.page]},
            "claims": [{"claim_id": "CLM-0001", "section_or_page_id": "SL-01", "location_type": "ppt_slide"}],
            "verification": {"results": [{"claim_id": "CLM-0001", "action": "revise",
                                          "support_status": "partially_supported", "valid_evidence_ids": ["EV::TEST"]}]},
            "source_ids": ["S1"], "source_records": [{"source_id": "S1", "url": "https://example.org/paper"}],
            "evidence_ids": ["EV::TEST"], "evidence_records": [{"evidence_id": "EV::TEST", "source_id": "S1"}],
        }
        self.output = {"completion_status": "partial", "final_ppt": {"storyline": P9_STORYLINE_OMITTED}, "change_log": []}
        self.review = {
            "version": 1, "task_id": self.task, "payload_sha256": snapshot_digest(self.payload),
            "sources_sha256": snapshot_digest(self.payload["source_records"]),
            "output_sha256": "0" * 64, "page_id": "SL-01", "claim_ids": ["CLM-0001"],
            "edits": [
                {"surface": "report_markdown", "before": "Before [EV::TEST]", "after": "After [EV::TEST]"},
                {"surface": 0, "before": "Before", "after": "After"},
                {"surface": "speaker_notes", "before": "Before", "after": "After"},
            ],
        }
        self.job = {"task_id": self.task, "payload": self.payload}
        self.dispatch = Mock(side_effect=lambda payload: (deepcopy(self.output), {"total_tokens": 0}))

    def test_configuration_requires_exact_task_payload_and_recovered_sources(self):
        value = base64.b64encode(json.dumps(self.review).encode()).decode()
        with patch.dict("os.environ", {"P9_REVIEWED_RECOVERY": self.task + ":" + value}):
            digest = self.review["sources_sha256"]
            self.assertEqual(load_review(self.job, digest), self.review)
            self.assertIsNone(load_review({**self.job, "task_id": "other"}, digest))
            with self.assertRaises(ValueError):
                load_review(self.job, None)
            with self.assertRaises(ValueError):
                load_review({**self.job, "payload": {**self.payload, "report": {}}}, digest)

    def test_assembly_scopes_edits_and_restores_full_validation(self):
        with patch("p9_reviewed_recovery.validate_final") as validate, patch(
            "p9_reviewed_recovery.snapshot_digest", return_value=self.review["output_sha256"]
        ):
            output, _ = assemble_reviewed_p9(self.dispatch, self.payload, self.review)
        amended, = self.dispatch.call_args.args
        self.assertEqual(amended["report"]["report_markdown"], "After [EV::TEST] neighbors")
        self.assertEqual(amended["ppt"]["pages"][0]["on_slide_text"], ["After"])
        self.assertEqual(amended["ppt"]["pages"][0]["speaker_notes"], "After notes")
        self.assertEqual(amended["claims"], [])
        self.assertEqual(self.page["on_slide_text"], ["Before"])
        self.assertEqual(output["change_log"][0]["action"], "revised")
        validate.assert_called_once_with(output, ["CLM-0001"], ["S1"], ["EV::TEST"], self.payload["verification"])

    def test_private_deploy_file_is_optional_and_bound_to_the_task(self):
        digest = self.review["sources_sha256"]
        with TemporaryDirectory() as directory:
            path = Path(directory) / "private_p9_review.json"
            with patch("p9_reviewed_recovery._PRIVATE_FILE", path), patch.dict("os.environ", {}, clear=True):
                self.assertIsNone(load_review(self.job, digest))
                path.write_text(json.dumps(self.review), encoding="utf-8")
                self.assertEqual(load_review(self.job, digest), self.review)
                self.assertIsNone(load_review({**self.job, "task_id": "other"}, digest))
                with self.assertRaises(ValueError):
                    load_review(self.job, None)
                with patch.dict("os.environ", {"P9_REVIEWED_RECOVERY": self.task + ":config"}):
                    with self.assertRaises(ValueError):
                        load_review(self.job, digest)

    def test_rejects_changed_citations_and_unapproved_output(self):
        changed = deepcopy(self.review)
        changed["edits"][0]["after"] = "After"
        with self.assertRaises(ValueError):
            assemble_reviewed_p9(self.dispatch, self.payload, changed)
        self.dispatch.assert_not_called()
        with patch("p9_reviewed_recovery.validate_final"), self.assertRaises(ValueError):
            assemble_reviewed_p9(self.dispatch, self.payload, self.review)

    def test_transition_rechecks_manifest_and_output(self):
        self.review["output_sha256"] = snapshot_digest(self.output)
        result = {"data": self.output, "reviewed_p9_recovery": review_audit(self.review)}
        verify_reviewed_transition(result, self.review)
        with self.assertRaises(ValueError):
            verify_reviewed_transition(result, None)
        with self.assertRaises(ValueError):
            verify_reviewed_transition({**result, "data": {}}, self.review)
