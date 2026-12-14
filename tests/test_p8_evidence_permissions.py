"""Offline regression tests for P8 claim-level evidence visibility."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from workflow_service import WorkflowService


def _verdict(claim_id, evidence_ids, status="supported"):
    partially_supported = status == "partially_supported"
    return {
        "claim_id": claim_id,
        "source_identity": {"matched": True, "source_ids": ["S1"]},
        "support_status": status,
        "issue_codes": ["none"],
        "explanation": "All listed evidence contributes to support.",
        "action": "revise" if partially_supported else "keep",
        "revised_claim": "Constrained statement" if partially_supported else None,
        "valid_evidence_ids": evidence_ids,
    }


class P8EvidencePermissionsTest(unittest.TestCase):
    def setUp(self):
        self.claims = {"claim_set_version": "1", "claims": [
            {"claim_id": "C1", "atomic_claim": "First statement", "cited_evidence_ids": ["E1"],
             "risk_level": "low", "claim_type": "other"},
            {"claim_id": "C2", "atomic_claim": "Second statement", "cited_evidence_ids": ["E2"],
             "risk_level": "low", "claim_type": "other"},
        ]}
        self.evidence = [
            {"evidence_id": eid, "source_id": "S1"} for eid in ("E1", "E2", "E3")
        ]
        self.sources = [{"source_id": "S1"}]
        self.router = Mock()
        self.router.for_stage.return_value = {"model": "mock-flash", "effort": "none"}

    def _verify(self, service):
        return service.verify_claims(self.claims, self.evidence, self.sources, "fast")

    def test_mixed_unauthorized_support_is_rejected_locally_without_extra_call(self):
        for ids, status in [
            (["E1", "E2", "E3"], "supported"),
            (["E1", "E2"], "supported"),
            (["E1", "E3"], "partially_supported"),
            (["E1", "outside-task"], "supported"),
            (["E2"], "supported"),
            ([], "supported"),
        ]:
            with self.subTest(ids=ids, status=status):
                def client(*args):
                    payload, validator = args[4], args[6]
                    self.assertEqual({item["evidence_id"] for item in payload["evidence_records"]}, {"E1", "E2"})
                    self.assertEqual(args[8], 3)
                    return validator({"results": [
                        _verdict("C1", ids, status), _verdict("C2", ["E2"]),
                    ]}), {"attempts": 1}

                model = Mock(side_effect=client)
                service = WorkflowService("", self.router, "", {"P8": "verify"}, model)
                output, usage, metadata = self._verify(service)
                first, second = output["results"]
                self.assertEqual((first["support_status"], first["action"]), ("cannot_determine", "mark_unverified"))
                self.assertEqual(first["valid_evidence_ids"], [])
                self.assertIsNone(first["revised_claim"])
                self.assertFalse(first["source_identity"]["matched"])
                self.assertEqual(second, _verdict("C2", ["E2"]))
                self.assertEqual(output["summary"]["supported"], 1)
                self.assertEqual(usage["attempts"], 1)
                self.assertEqual(metadata["batches"], 1)
                model.assert_called_once()

    def test_legacy_cache_hit_is_checked_without_model_call_or_rewriting_entry(self):
        def client(*args):
            return args[6]({"results": [
                _verdict("C1", ["E1"]), _verdict("C2", ["E2"]),
            ]}), {"attempts": 1}

        model = Mock(side_effect=client)
        with TemporaryDirectory() as directory:
            service = WorkflowService("", self.router, "", {"P8": "verify"}, model, response_cache_dir=directory)
            service.set_task_context("offline-cache-task")
            first_output, _, _ = self._verify(service)
            self.assertEqual(first_output["results"][0], _verdict("C1", ["E1"]))
            cache_file, = Path(directory).glob("*.json")
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            cached["output"]["results"][0]["valid_evidence_ids"].extend(["E2", "E3"])
            legacy_bytes = json.dumps(cached).encode("utf-8")
            cache_file.write_bytes(legacy_bytes)

            output, usage, _ = self._verify(service)
            self.assertEqual(output["results"][0]["support_status"], "cannot_determine")
            self.assertEqual(output["results"][0]["valid_evidence_ids"], [])
            self.assertEqual(output["results"][1], _verdict("C2", ["E2"]))
            self.assertEqual(usage["attempts"], 0)
            self.assertEqual(cache_file.read_bytes(), legacy_bytes)
            model.assert_called_once()

    def test_assigned_evidence_must_also_have_been_shown(self):
        verdict = WorkflowService.enforce_current_citation(
            _verdict("C1", ["E1"]), self.claims["claims"][0], {"E2"}
        )
        self.assertEqual(verdict["action"], "mark_unverified")
        self.assertEqual(verdict["valid_evidence_ids"], [])

    def test_distinct_conditions_and_numeric_values_are_verified_separately(self):
        seen = []

        def client(*args):
            batch = args[4]["claims"]["claims"]
            seen.extend(row["claim_id"] for row in batch)
            return args[6]({"results": [_verdict(row["claim_id"], ["E1"]) for row in batch]}), {"attempts": 1}

        claims = {"claim_set_version": "1", "claims": [
            {**self.claims["claims"][0], "claim_id": claim_id, "atomic_claim": text}
            for claim_id, text in (
                ("C1", "材料在本次记录的实验室检测条件下通过了连续负载耐久性测试"),
                ("C2", "材料在本次记录的实验室检测条件下通过了连续负载耐久性测试，仅限甲组"),
                ("C3", "材料失效率为5.5%"),
                ("C4", "材料失效率为55%"),
                ("C5", "材料在本次记录的实验室检测条件下通过了连续负载耐久性测试。"),
            )
        ]}
        service = WorkflowService("", self.router, "", {"P8": "verify"}, client)
        output, _, metadata = service.verify_claims(claims, self.evidence, self.sources, "fast")

        self.assertEqual(seen, ["C1", "C2", "C3", "C4"])
        self.assertEqual([row["claim_id"] for row in output["results"]], ["C1", "C2", "C3", "C4", "C5"])
        self.assertEqual(metadata["unique_claims"], 4)
