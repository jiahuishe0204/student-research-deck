import json
import unittest
import uuid

from production_artifacts import build_final_artifacts, publish_final_artifacts
from workflow_validation import P9_STORYLINE_OMITTED


class Lifecycle:
    def __init__(self): self.calls = []
    def publish(self, **values): self.calls.append(values); return {"status": "published", **values}


class ProductionArtifactsTests(unittest.TestCase):
    def setUp(self):
        self.final = {"final_report": {"markdown": "# Report\n\n" + "中" * 8000},
                      "final_ppt": {"deck_title": "Deck", "storyline": "Story",
                                    "pages": [{"page_id": "SL-01", "title": "One"}]}}
        self.payload = {"source_records": [{"source_id": "S1"}],
                        "evidence_records": [{"evidence_id": "E1"}], "evidence_version": "1.0"}

    def test_builds_three_deterministic_private_artifacts(self):
        artifacts = build_final_artifacts("TASK-12345678", self.final, self.payload)
        self.assertEqual([item["kind"] for item in artifacts], ["report", "ppt_content", "references"])
        self.assertEqual([item["extension"] for item in artifacts], ["md", "json", "json"])
        self.assertTrue(all(uuid.UUID(item["artifact_id"]) for item in artifacts))
        self.assertEqual(artifacts, build_final_artifacts("TASK-12345678", self.final, self.payload))
        self.assertTrue(artifacts[0]["body"].endswith("\n"))
        self.assertEqual(json.loads(artifacts[2]["body"])["sources"][0]["source_id"], "S1")

    def test_publishes_only_after_complete_p9_shape(self):
        lifecycle = Lifecycle()
        published = publish_final_artifacts(lifecycle, "TASK-12345678", self.final, self.payload)
        self.assertEqual(len(published), 3)
        self.assertEqual(len({item["artifact_id"] for item in lifecycle.calls}), 3)
        self.assertEqual([item["completion_status"] for item in lifecycle.calls], ["completed"] * 3)
        with self.assertRaises(ValueError):
            build_final_artifacts("TASK-12345678", {"final_report": {}}, self.payload)

    def test_storyline_partial_publishes_report_pages_and_references(self):
        markdown = self.final["final_report"]["markdown"]
        self.final["final_ppt"]["storyline"] = P9_STORYLINE_OMITTED
        self.final["completion_status"] = "partial"
        self.final["omissions"] = [{"scope": "ppt_storyline", "claim_ids": ["CLM-0001"]}]
        self.final["change_log"] = [{"claim_id": "CLM-0001", "action": "withheld", "reason": "主线暂缓"}]
        class AtomicLifecycle(Lifecycle):
            def publish(self, **values):
                super().publish(**values)
                return {"status": "published" if len(self.calls) == 3 else "uploaded"}

        lifecycle = AtomicLifecycle()
        publish_final_artifacts(lifecycle, "TASK-12345678", self.final, self.payload)
        report, ppt, references = lifecycle.calls
        self.assertEqual([item["completion_status"] for item in lifecycle.calls], ["partial"] * 3)
        self.assertIn("PPT 主线仍需核验", report["body"])
        self.assertTrue(report["body"].endswith(markdown + "\n"))
        self.assertEqual(self.final["final_report"]["markdown"], markdown)
        deck, refs = json.loads(ppt["body"]), json.loads(references["body"])
        self.assertEqual(deck["storyline"], P9_STORYLINE_OMITTED)
        self.assertEqual(deck["pages"], self.final["final_ppt"]["pages"])
        self.assertEqual(deck["omissions"], self.final["omissions"])
        self.assertEqual(refs["completion_status"], "partial")
        self.assertEqual(refs["sources"][0]["source_id"], "S1")

        for changes in ([], [{"claim_id": "CLM-0002", "action": "withheld"}], self.final["change_log"] * 2):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "省略范围与变更记录不一致"):
                build_final_artifacts("TASK-12345678", {**self.final, "change_log": changes}, self.payload)

        self.final["final_report"]["markdown"] = markdown[:-1]
        with self.assertRaisesRegex(ValueError, "7999"):
            publish_final_artifacts(Lifecycle(), "TASK-12345678", self.final, self.payload)

    def test_terminal_publication_requires_all_files(self):
        lifecycle = Lifecycle()
        lifecycle.publish = lambda **values: {"status": "uploaded"}
        with self.assertRaisesRegex(RuntimeError, "原子发布"):
            publish_final_artifacts(lifecycle, "TASK-12345678", self.final, self.payload)

    def test_references_keep_source_metadata_without_article_body(self):
        source = self.payload["source_records"][0]
        source.update(url="https://example.org/paper", full_text="P4 article body",
                      abstract="Article abstract", authors=["Author", {"body": "hidden"}],
                      source_records=[{"source_id": "S1", "url": "https://example.org/copy",
                                       "full_text": "nested body"}])
        artifacts = build_final_artifacts("TASK-12345678", self.final, self.payload)
        self.assertEqual(json.loads(artifacts[2]["body"])["sources"],
                         [{"source_id": "S1", "url": "https://example.org/paper", "authors": ["Author"],
                           "source_records": [{"source_id": "S1", "url": "https://example.org/copy"}]}])
        self.assertEqual(source["full_text"], "P4 article body")

    def test_references_exclude_invalid_and_credential_bearing_links(self):
        self.payload["source_records"] = [
            {"source_id": "invalid", "url": "https://example.org:invalid/page"},
            {"source_id": "signed", "url": "https://example.org/paper?X-Amz-Signature=example",
             "source_records": [{"url": "https://example.org/paper?access_token=example"}]},
            {"source_id": "public", "url": "https://example.org/search?q=paper"},
        ]
        artifacts = build_final_artifacts("TASK-12345678", self.final, self.payload)
        self.assertEqual(json.loads(artifacts[2]["body"])["sources"], [
            {"source_id": "invalid"},
            {"source_id": "signed", "source_records": [{}]},
            {"source_id": "public", "url": "https://example.org/search?q=paper"},
        ])


if __name__ == "__main__":
    unittest.main()
