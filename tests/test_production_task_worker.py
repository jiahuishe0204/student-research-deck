import copy
import json
import unittest
from unittest.mock import Mock, patch

from production_task_worker import execute_next_job
from production_artifacts import publish_final_artifacts
from report_citations import render_linked_report
from workflow_service import WorkflowService


class Queue:
    def __init__(self, job):
        self.job = job
        self.finished = []

    def claim_transition(self):
        return None

    def claim_next(self):
        return self.job

    def finish(self, job, **values):
        self.finished.append((job, values))
        return True


class Workflow:
    def __init__(self):
        self.task_id = None

    def set_task_context(self, task_id):
        self.task_id = task_id

    def create_intent(self, topic, tier):
        return {"topic": topic, "tier": tier}


class ProductionTaskWorkerTests(unittest.TestCase):
    def test_empty_queue_is_safe(self):
        self.assertEqual(execute_next_job(Queue(None), Workflow()),
                         {"accepted": False, "reason": "empty"})

    def test_claimed_stage_saves_result(self):
        job = {"job_id": "j1", "task_id": "TASK-1", "stage": "P1", "attempt": 1,
               "payload": {"topic": "CRISPR", "tier": "fast"}, "lease_token": "lease"}
        queue, workflow = Queue(job), Workflow()
        result = execute_next_job(queue, workflow, advance_job=lambda *args, **kwargs: "awaiting_clarification")
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(workflow.task_id, "TASK-1")
        self.assertEqual(queue.finished[0][1]["result"]["data"]["topic"], "CRISPR")
        self.assertEqual(result["next"], "transition_pending")

    def test_failure_is_requeued_without_payload_or_secret_in_error(self):
        class BrokenWorkflow(Workflow):
            def create_intent(self, topic, tier):
                raise RuntimeError("sensitive detail")
        job = {"job_id": "j1", "task_id": "TASK-1", "stage": "P1", "attempt": 1,
               "payload": {"topic": "CRISPR", "tier": "fast"}, "lease_token": "lease"}
        queue = Queue(job)
        with self.assertRaises(RuntimeError):
            execute_next_job(queue, BrokenWorkflow(), advance_job=lambda *args, **kwargs: None)
        self.assertEqual(queue.finished[0][1], {"error_code": "RuntimeError", "retry_delay_seconds": 60})

    def test_third_failure_is_terminal(self):
        class BrokenWorkflow(Workflow):
            def create_intent(self, topic, tier):
                raise RuntimeError("failed")
        job = {"job_id": "j1", "task_id": "TASK-1", "stage": "P1", "attempt": 3,
               "payload": {"topic": "CRISPR", "tier": "fast"}, "lease_token": "lease"}
        queue = Queue(job)
        with self.assertRaises(RuntimeError):
            execute_next_job(queue, BrokenWorkflow(), advance_job=lambda *args, **kwargs: None)
        self.assertEqual(queue.finished[0][1], {"error_code": "RuntimeError", "retry_delay_seconds": None})

    def test_transition_is_retried_without_rerunning_model(self):
        transition = {"job_id": "j1", "task_id": "TASK-1", "stage": "P2", "attempt": 1,
                      "payload": {}, "result": {"data": {"plan": True}},
                      "transition_attempt": 1, "lease_token": "transition-lease"}
        class TransitionQueue(Queue):
            def claim_transition(self): return transition
            def claim_next(self): raise AssertionError("model job must not be claimed")
            def finish_transition(self, job, **values): self.transition_finished=(job,values); return True
        queue = TransitionQueue(None)
        result = execute_next_job(queue, Workflow(),
                                  advance_job=lambda *args, **kwargs: "P3")
        self.assertEqual(result["status"], "advanced")
        self.assertEqual(result["next"], "P3")
        self.assertEqual(queue.transition_finished[1], {})

    def test_p9_transition_builds_publisher_lazily(self):
        transition = {"job_id": "j9", "task_id": "TASK-1", "stage": "P9", "attempt": 1,
                      "payload": {}, "result": {"data": {"final_report": {}}},
                      "transition_attempt": 1, "lease_token": "transition-lease"}
        class TransitionQueue(Queue):
            def claim_transition(self): return transition
            def finish_transition(self, job, **values): return True
        publishers = []
        def factory():
            publishers.append(True)
            return lambda *args: None
        def advance_p9(queue, job, result, **values):
            self.assertTrue(callable(values["publisher"]))
            return "completed"
        result = execute_next_job(TransitionQueue(None), Workflow(), advance_job=advance_p9,
                                  publisher_factory=factory)
        self.assertEqual(result["next"], "completed")
        self.assertEqual(publishers, [True])

    def test_p9_storyline_only_omission_reaches_private_partial_publication(self):
        original = "所有样品都能通过长期测试"
        evidence_id = "EV::S1::001"
        payload = {
            "verification": {"results": [{"claim_id": "CL-1", "action": "remove", "explanation": "范围无依据"}]},
            "report": {"report_title": "测试报告",
                       "report_markdown": "记" * 8100 + f"[{evidence_id}]"},
            "ppt": {"deck_title": "测试汇报", "storyline": original + "，因此可以继续。",
                    "pages": [{"page_id": "SL-01", "title": "测试记录", "on_slide_text": ["记录批次"]}]},
            "claims": [{"claim_id": "CL-1", "location_type": "ppt_slide", "section_or_page_id": "SL-01",
                        "original_text": original, "atomic_claim": original}],
            "evidence_ids": [evidence_id], "source_ids": ["S1"],
            "evidence_records": [{"evidence_id": evidence_id, "source_id": "S1", "fact": "记录批次"}],
            "source_records": [{"source_id": "S1", "title": "测试记录", "url": "https://example.org/evidence"}],
        }
        job = {"task_id": "TASK-TEST", "stage": "P9", "payload": payload}
        before = copy.deepcopy(job)
        model = Mock(side_effect=AssertionError("P9 must run offline"))
        workflow = WorkflowService("", None, "", {}, model)
        class PartialQueue(Queue):
            transition = None

            def claim_transition(self):
                return self.transition

            def finish_transition(self, job, **values):
                return True

        queue = PartialQueue(job)
        assembled = execute_next_job(queue, workflow)["result"]
        self.assertEqual(assembled["data"]["completion_status"], "partial")
        self.assertEqual(assembled["usage"]["total_tokens"], 0)
        queue.transition = {**job, "result": assembled}
        artifacts = []
        class Lifecycle:
            def publish(self, **values):
                artifacts.append(values)
                return {"status": "published" if len(artifacts) == 3 else "uploaded"}

        publication = execute_next_job(queue, workflow, publisher_factory=lambda: (
            lambda task, delivery, stage_payload: publish_final_artifacts(Lifecycle(), task, delivery, stage_payload)
        ))

        self.assertEqual(publication["next"], "partial")
        self.assertEqual([item["kind"] for item in artifacts], ["report", "ppt_content", "references"])
        self.assertEqual([item["completion_status"] for item in artifacts], ["partial"] * 3)
        self.assertIn("https://example.org/evidence", artifacts[0]["body"])
        self.assertIn("PPT 主线仍需核验", artifacts[0]["body"])
        self.assertEqual(json.loads(artifacts[1]["body"])["pages"][0]["on_slide_text"], ["记录批次"])
        self.assertTrue(all(original not in item["body"] for item in artifacts))
        self.assertEqual(job, before)
        model.assert_not_called()

    def test_p9_recovers_sources_for_execution_and_checks_snapshot_before_publication(self):
        evidence = {"evidence_id": "EV::S1::001", "source_id": "S1", "fact": "Verified text"}
        source = {"source_id": "S1", "full_text": "Raw article",
                  "source_records": [{"source_id": "S1", "url": "https://example.org/paper",
                                      "full_text": "Nested article"}]}
        citation = {"source_id": "S1", "source_records": [{"source_id": "S1", "url": "https://example.org/paper"}]}
        p4 = {"job_key": "P4:S1", "status": "succeeded", "payload": {"source_record": source},
              "result": {"data": {"source_id": "S1", "evidence_records": [copy.deepcopy(evidence)]}}}
        payload = {"source_records": [], "evidence_records": [evidence]}
        job = {"task_id": "TASK-1", "stage": "P9", "payload": payload}

        class RecoveryQueue(Queue):
            transition = None

            def stage_jobs(self, *, task_id, stage):
                self.request = (task_id, stage)
                return [p4]

            def claim_transition(self):
                return self.transition

            def finish_transition(self, job, **values):
                self.transition_status = values
                return True

        queue = RecoveryQueue(job)
        with patch("production_task_worker._dispatch", return_value={"final_report": {}}) as dispatch:
            execute_next_job(queue, Workflow())
        self.assertEqual(queue.request, ("TASK-1", "P4"))
        self.assertEqual(dispatch.call_args.args[1]["payload"]["source_records"], [citation])
        self.assertEqual(payload["source_records"], [])

        queue.transition = {**job, "result": queue.finished[0][1]["result"]}
        publications = []
        execute_next_job(queue, Workflow(), publisher_factory=lambda: lambda *args: publications.append(args))
        self.assertEqual(publications[0][2]["source_records"], [citation])
        self.assertEqual(payload["source_records"], [])

        source["source_records"][0]["url"] = "https://example.org/different"
        with self.assertRaisesRegex(ValueError, "装配快照不一致"):
            execute_next_job(queue, Workflow(), publisher_factory=lambda: self.fail("must not publish"))
        self.assertEqual(len(publications), 1)

        queue.transition = None
        p4["result"]["data"]["evidence_records"][0]["fact"] = "Different text"
        with patch("production_task_worker._dispatch") as dispatch:
            with self.assertRaisesRegex(ValueError, "证据与 P4 作业不一致"):
                execute_next_job(queue, Workflow())
        dispatch.assert_not_called()

        p4["result"]["data"]["evidence_records"][0]["fact"] = evidence["fact"]
        source["source_records"][0]["url"] = "https://"
        payload["source_records"] = [{"source_id": "S2", "url": "https://example.org/cited"}]
        payload["evidence_records"] = [evidence, {"source_id": "S2", "evidence_id": "EV::S2::001"}]

        def render_report(workflow, dispatch_job, root):
            values = dispatch_job["payload"]
            return {"report": render_linked_report(
                values["markdown"], values["evidence_records"], values["source_records"]
            )}

        payload["markdown"] = "Unrelated evidence[EV::S2::001]。"
        with patch("production_task_worker._dispatch", side_effect=render_report):
            execute_next_job(queue, Workflow())
        payload["markdown"] = "Claim[EV::S1::001]。"
        with patch("production_task_worker._dispatch", side_effect=render_report):
            with self.assertRaisesRegex(ValueError, "报告证据缺少可点击的来源网址 S1"):
                execute_next_job(queue, Workflow())

    def test_report_and_ppt_requests_keep_evidence_without_sending_source_bodies(self):
        workflow = Workflow()
        workflow.create_report = Mock(return_value={})
        workflow.create_ppt = Mock(return_value={})
        workflow.verify_claims = Mock(return_value={})
        evidence = [{"source_id": "S1", "evidence_id": "E1", "excerpt": "Verified excerpt"}]
        source = {"source_id": "S1", "title": "Study", "abstract": "Study abstract",
                  "full_text": "Raw article",
                  "source_records": [{"url": "https://example.org/paper", "body": "Nested article"}]}
        patent = {"source_id": "P1", "patent_id": "DOC-1", "patent_number": "EP1001A1",
                  "publication_date": "2024-09-18", "application_date": "2023-01-10",
                  "assignee": "Example", "authority": "EP", "patent_family_id": "Family 1"}
        trial = {"source_id": "T1", "trial_id": "NCT01234567", "nct_id": "NCT01234567",
                 "registry_id": "Registry 1"}
        payload = {"tier": "fast", "intent": {}, "plan": {}, "report": {}, "claims": {},
                   "evidence": evidence, "sources": [source, patent, trial]}
        for stage in ("P5", "P6", "P8"):
            execute_next_job(Queue({"task_id": "TASK-1", "stage": stage, "payload": payload}), workflow)
        workflow.create_report.assert_called_once_with({}, {}, evidence, "fast", [], [])
        model_sources = [{"source_id": "S1", "title": "Study", "abstract": "Study abstract",
                          "source_records": [{"url": "https://example.org/paper"}]}, patent, trial]
        workflow.create_ppt.assert_called_once_with({}, {}, evidence, [], {}, "fast", {},
                                                   model_sources)
        workflow.verify_claims.assert_called_once_with({}, evidence, model_sources, "fast", None)
        self.assertEqual(source["full_text"], "Raw article")

    def test_transition_records_only_allowlisted_config_diagnostic(self):
        transition = {"job_id": "j9", "task_id": "TASK-1", "stage": "P9", "attempt": 1,
                      "payload": {}, "result": {"data": {}},
                      "transition_attempt": 1, "lease_token": "transition-lease"}

        class TransitionQueue(Queue):
            def claim_transition(self): return transition
            def finish_transition(self, job, **values): self.transition_finished = values; return True

        queue = TransitionQueue(None)
        with self.assertRaisesRegex(RuntimeError, "缺少必要变量"):
            execute_next_job(queue, Workflow(), publisher_factory=lambda: (_ for _ in ()).throw(
                RuntimeError("生产环境缺少必要变量：COS_BUCKET")))
        self.assertEqual(queue.transition_finished["error_code"],
                         "RuntimeError:生产环境缺少必要变量：COS_BUCKET")

    def test_transition_never_persists_untrusted_runtime_error_message(self):
        transition = {"job_id": "j9", "task_id": "TASK-1", "stage": "P9", "attempt": 1,
                      "payload": {}, "result": {"data": {}},
                      "transition_attempt": 1, "lease_token": "transition-lease"}

        class TransitionQueue(Queue):
            def claim_transition(self): return transition
            def finish_transition(self, job, **values): self.transition_finished = values; return True

        queue = TransitionQueue(None)
        with self.assertRaisesRegex(RuntimeError, "provider secret"):
            execute_next_job(queue, Workflow(), publisher_factory=lambda: (_ for _ in ()).throw(
                RuntimeError("provider secret")))
        self.assertEqual(queue.transition_finished["error_code"], "RuntimeError")


if __name__ == "__main__":
    unittest.main()
