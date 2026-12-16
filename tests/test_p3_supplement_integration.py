"""Exercise the same new topic through the Worker and blue/green P3 entrypoints."""

import unittest
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import call, patch

from production_orchestrator import advance
from production_task_queue import PostgresTaskQueue
from production_task_worker import _dispatch, _stage_result
from research_pipeline import search_and_screen_sources
from research_sources import (
    assess_source_quality, merge_search_results, merge_source_records, plan_search_queries,
    plan_supplemental_queries, screen_sources_with_quality,
)
from scf_transition import plan_next_stage
from test_production_orchestrator import Queue
from test_reviewed_source_recovery import Connection, Database, FIX_KEY, REVIEWED_QUERIES, TASK


TOPIC = "用数字图像测量单片植物叶面积的准确性"
PLAN = {"search_concepts": {
    "core_terms": ["leaf area", "digital image", "measurement accuracy"],
    "methods": ["image analysis", "image segmentation"],
    "evaluation": ["leaf area meter", "reference measurements"],
}, "questions": [{"question_id": f"Q{n}"} for n in range(1, 4)]}


def record(n):
    source = {"source_id": f"FIXTURE-{n}", "source": "Test fixture",
              "title": f"Synthetic measurement fixture {n}", "abstract": "Synthetic method record",
              "publication_types": ["Research Article"], "access": "abstract"}
    if n == 1:
        source.update(access="full_text", full_text="Synthetic full text")
    return source


class ScreeningModel:
    def __init__(self):
        self.batches = []

    def screen_sources(self, topic, plan, candidates, tier):
        self.batches.append([item["source_id"] for item in candidates])
        decisions = [{"source_id": item["source_id"], "status": "keep",
                      "question_ids": ["Q1", "Q2", "Q3"], "intended_uses": [],
                      "reason": "Synthetic relevant source", "priority": "high",
                      "relevance_score": 0.9, "evidence_type": "methods", "flags": []}
                     for item in candidates]
        summary = {"candidate_count": len(decisions), "keep_count": len(decisions),
                   "reserve_count": 0, "drop_count": 0, "open_issues": []}
        return {"screening_version": "fixture", "topic": topic, "decisions": decisions,
                "summary": summary}, {"total_tokens": len(candidates), "attempts": 1}


class SupplementIntegrationTests(unittest.TestCase):
    def test_real_task_fixture_has_explicit_plan_and_bounded_query_history(self):
        fixture = json.loads((Path(__file__).parent / "fixtures" / "query_contract_leaf_area.json").read_text())
        self.assertEqual(set(fixture["search_concepts"]), {"m1", "m2", "m3"})
        self.assertEqual(len(fixture["historical_queries"]), 3)
        self.assertEqual(len(fixture["supplement_queries"]), 2)
        self.assertEqual(plan_supplemental_queries(
            {"search_concepts": fixture["search_concepts"]}, fixture["topic"], fixture["historical_queries"]
        ), [])

    def test_reviewed_queries_are_bounded_anchor_matched_and_only_path_used(self):
        review = {"reviewed_anchors": ["heart valve", "aortic valve"],
                  "reviewed_queries": [
                      '"heart valve" OR "aortic valve" organoid calcification',
                      '"aortic valve" calcification three-dimensional model',
                  ]}
        queries = plan_supplemental_queries({}, TOPIC, [], **review)
        self.assertEqual(queries, review["reviewed_queries"])
        planner_query = '"heart valve" AND "calcification assay"'
        self.assertEqual(plan_supplemental_queries({}, TOPIC, [],
                                                   reviewed_anchors=["heart valve"],
                                                   reviewed_queries=[planner_query]), [planner_query])
        self.assertEqual(plan_supplemental_queries({}, TOPIC, [planner_query],
                                                   reviewed_anchors=["heart valve"],
                                                   reviewed_queries=[planner_query]), [])
        with self.assertRaises(ValueError):
            plan_supplemental_queries({}, TOPIC, [], reviewed_anchors=["heart valve"],
                                      reviewed_queries=["calcification only"])

    def test_single_core_initial_and_supplement_queries_keep_the_subject_anchor(self):
        plan = {"search_concepts": {"core_terms": ["heart valve"],
                                    "methods": ["calcification assay", "three-dimensional model"]}}
        initial = plan_search_queries(plan, TOPIC)
        extra = plan_supplemental_queries(plan, TOPIC, initial)
        self.assertTrue(initial)
        self.assertEqual(initial[0], '"heart valve"')
        self.assertTrue(all('"heart valve"' in query for query in initial + extra))
        self.assertFalse(any(query == "calcification assay" for query in initial + extra))

    def test_core_only_plan_starts_with_its_anchor(self):
        self.assertEqual(plan_search_queries({"search_concepts": {"core_terms": ["heart valve"]}}, TOPIC),
                         ['"heart valve"'])

    def test_unanchored_legacy_plan_reports_diagnostic_without_provider_or_supplement_screening(self):
        candidates = merge_source_records([record(n) for n in range(1, 4)])
        prior, _ = ScreeningModel().screen_sources(TOPIC, PLAN, candidates, "fast")
        with patch("research_sources.search_all") as search:
            workflow = ScreeningModel()
            screening, usage, _, update = screen_sources_with_quality(
                workflow, "中文主题", {"search_concepts": {"检测": ["Alizarin Red"]}}, candidates,
                prior_screening=prior, queries=["历史查询"], environ={},
            )
        search.assert_not_called()
        self.assertEqual(workflow.batches, [])
        self.assertEqual(usage["total_tokens"], 0)
        self.assertEqual(update["diagnostic"]["code"], "no_confirmed_query_anchors")
        self.assertEqual(screening["retrieval_planning"], update["diagnostic"])

    def test_reviewed_path_does_not_add_patsnap_queries(self):
        candidates = merge_source_records([record(n) for n in range(1, 4)])
        prior, _ = ScreeningModel().screen_sources(TOPIC, PLAN, candidates, "fast")
        review = {"anchors": ["heart valve"],
                  "queries": ['"heart valve" organoid calcification']}
        with patch("research_sources.search_all", return_value={"query": review["queries"][0], "records": [], "errors": []}) as search, \
             patch("research_sources.search_patsnap_literature") as patsnap:
            screen_sources_with_quality(
                ScreeningModel(), TOPIC, PLAN, candidates, prior_screening=prior,
                queries=[], source_query_review=review, environ={"PATSNAP_API_KEY": "configured"},
            )
        self.assertEqual([call.args[0] for call in search.call_args_list], review["queries"])
        patsnap.assert_not_called()

    def test_invalid_review_fails_before_screening_or_provider_work(self):
        candidates = merge_source_records([record(n) for n in range(1, 4)])
        workflow = ScreeningModel()
        with patch("research_sources.search_all") as search:
            with self.assertRaises(ValueError):
                screen_sources_with_quality(
                    workflow, TOPIC, PLAN, candidates, source_query_review={"version": 2, "anchors": ["heart valve"], "queries": ["heart valve assay"]},
                )
        search.assert_not_called()
        self.assertEqual(workflow.batches, [])

    def test_pipeline_rejects_review_before_initial_provider_or_without_candidates(self):
        review = {"version": 2, "anchors": ["heart valve"], "queries": ["heart valve assay"]}
        with patch("research_pipeline.search_all") as search, patch("research_pipeline.search_patsnap_literature") as patsnap:
            with self.assertRaises(ValueError):
                search_and_screen_sources(ScreeningModel(), topic=TOPIC, plan=PLAN,
                                          source_query_review=review, environ={"PATSNAP_API_KEY": "configured"})
        search.assert_not_called()
        patsnap.assert_not_called()

    def test_worker_screen_forwards_valid_review_query(self):
        candidates = merge_source_records([record(n) for n in range(1, 4)])
        prior, _ = ScreeningModel().screen_sources(TOPIC, PLAN, candidates, "fast")
        review = {"version": 1, "anchors": ["heart valve"],
                  "queries": ['"heart valve" organoid calcification']}
        job = {"stage": "P3", "task_id": "fixture-review", "payload": {
            "topic": TOPIC, "plan": PLAN, "tier": "fast", "sources": candidates,
            "search": {"queries": [], "errors": []}, "prior_screening": prior,
            "source_query_review": review,
        }}
        with patch("research_sources.search_all", return_value={"query": review["queries"][0], "records": [], "errors": []}) as search:
            _dispatch(ScreeningModel(), job, Path("."))
        self.assertEqual([call.args[0] for call in search.call_args_list], review["queries"])

    def test_initial_candidate_cap_does_not_exclude_later_queries(self):
        initial = merge_search_results(
            [{"query": "first", "records": [record(n) for n in range(11, 24)]},
             {"query": "later", "records": [record(1), record(2)]}],
            12, distribute=True,
        )["records"]
        self.assertIn("FIXTURE-1", {item["source_id"] for item in initial})
        self.assertIn("FIXTURE-2", {item["source_id"] for item in initial})
        self.assertEqual(len(initial), 12)

    def check_candidate(self, source_count):
        candidates = merge_source_records([record(n) for n in range(1, 4)])
        initial_queries = plan_search_queries(PLAN, TOPIC)
        extra_queries = plan_supplemental_queries(PLAN, TOPIC, initial_queries)
        self.assertEqual(len(extra_queries), 2)
        self.assertFalse(set(initial_queries) & set(extra_queries))
        self.assertNotIn(extra_queries[0], plan_supplemental_queries(PLAN, TOPIC, initial_queries + [
            "  " + extra_queries[0].upper() + " ",
        ]))
        self.assertIn('"leaf area" AND "image analysis"', extra_queries)

        def provider(query, **opts):
            self.assertFalse(opts["include_patsnap"])
            records = [record(1)] if query == extra_queries[0] else [record(n) for n in range(4, source_count + 1)]
            return {"query": query, "records": records, "errors": []}

        workflow = ScreeningModel()
        queued = Queue()
        payload = {"topic": TOPIC, "plan": PLAN, "tier": "fast", "intent": {"normalized_topic": TOPIC}}
        retrieval_job = {"task_id": "fixture-leaf", "stage": "P3", "job_key": "P3:retrieve",
                         "payload": payload}
        advance(queued, retrieval_job, {"data": {"records": candidates, "queries": initial_queries}},
                root=Path("."))
        screen_job = queued.enqueued.pop()
        with patch.dict("os.environ", {"PATSNAP_API_KEY": ""}), patch(
            "research_sources.search_all", side_effect=provider
        ) as search, patch("research_sources.search_europe_pmc", side_effect=AssertionError("unexpected HTTP")):
            result = _stage_result(_dispatch(workflow, screen_job, Path(".")))
            self.assertEqual([call.args[0] for call in search.call_args_list], extra_queries)
        self.assertEqual(result["usage"]["total_tokens"], source_count)
        self.assertEqual(result["data"]["retrieval"]["queries"], initial_queries + extra_queries)
        self.assertEqual(workflow.batches, [["FIXTURE-1", "FIXTURE-2", "FIXTURE-3"],
                                            [f"FIXTURE-{n}" for n in range(4, source_count + 1)]])
        gate = result["data"]["screening"]["quality_gate"]
        self.assertEqual(gate["usable_count"], source_count)

        replay_model = ScreeningModel()
        replay = search_and_screen_sources(replay_model, topic=TOPIC, plan=PLAN, candidate_records=candidates,
                                           previous_queries=initial_queries, search_fn=provider, environ={})
        self.assertEqual(replay["screening"]["quality_gate"], gate)
        self.assertEqual(replay_model.batches, workflow.batches)
        preview_jobs = plan_next_stage(None, screen_job, result)
        if source_count == 8:
            self.assertTrue(gate["passed"])
            self.assertEqual(advance(queued, screen_job, result, root=Path(".")), "P4")
            self.assertEqual({item["job_key"] for item in queued.enqueued},
                             {f"P4:FIXTURE-{n}" for n in range(1, 9)})
            self.assertTrue(all(item["stage"] == "P4" for item in preview_jobs))
            self.assertEqual(len(preview_jobs), 8)
            queued.jobs = {
                "P1": [{"status": "succeeded", "result": {"data": payload["intent"]}}],
                "P2": [{"status": "succeeded", "result": {"data": PLAN}}],
                "P3": [{**screen_job, "status": "succeeded", "result": result}],
                "P4": [{**job, "status": "succeeded", "result": {"data": {
                    "source_id": job["payload"]["source_record"]["source_id"],
                    "evidence_records": [{"evidence_id": "ev:" + job["job_key"],
                                          "source_id": job["payload"]["source_record"]["source_id"]}],
                }}} for job in queued.enqueued],
            }
            self.assertEqual(advance(queued, queued.enqueued[-1], {"data": {}}, root=Path(".")), "P5")
            carried = queued.enqueued[-1]["payload"]["sources"]
            self.assertEqual({source["source_id"] for source in carried},
                             {source["source_id"] for source in result["data"]["sources"]})
            self.assertEqual(carried[0]["access"], "full_text")
        else:
            self.assertFalse(gate["passed"])
            with self.assertRaisesRegex(RuntimeError, "来源质量门未通过"):
                advance(queued, screen_job, result, root=Path("."))
            self.assertEqual(queued.enqueued, [])
            self.assertEqual([item["stage"] for item in preview_jobs], ["P9"])
            self.assertEqual(preview_jobs[0]["payload"]["completion_status"], "partial")

    def test_only_new_sources_are_screened_and_saved_for_p4(self):
        self.check_candidate(8)

    def test_seven_sources_cannot_start_p4(self):
        self.check_candidate(7)

    def test_trusted_reviewed_recovery_does_not_advance_seven_usable_sources(self):
        self.check_reviewed_recovery(7)

    def test_trusted_reviewed_recovery_carries_eight_sources_into_p4_and_p5(self):
        self.check_reviewed_recovery(8)

    def check_reviewed_recovery(self, usable_count):
        legacy_plan = {
            "search_concepts": {
                "m1": ["leaf area measurement", "leaf area morphology"],
                "m2": ["leaf surface image acquisition", "leaf imaging calibration"],
                "m3": ["digital image segmentation", "image threshold calibration"],
                "m4": ["area evaluation repeatability", "pixel scale method"],
                "m5": ["leaf area reference methods", "measurement error propagation"],
            },
            "questions": PLAN["questions"],
        }
        initial_queries = [group[0] for group in legacy_plan["search_concepts"].values()]
        initial_queries.append("Patsnap: leaf area measurement")
        first_extras = ["leaf area morphology", "leaf imaging calibration"]
        recovery_extras = ["image threshold calibration", "pixel scale method"]
        db = Database(plan=legacy_plan, initial_queries=initial_queries,
                      first_extras=first_extras, recovery_extras=recovery_extras)
        first = {**record(1), "source": "Crossref", "doi": "10.0000/reviewed-leaf-fixture"}
        candidates = merge_source_records([first, *(record(n) for n in range(2, 5))])
        screening, _ = ScreeningModel().screen_sources(db.task[1], legacy_plan, candidates, "fast")
        screening["quality_gate"] = assess_source_quality(legacy_plan, candidates, screening, "fast")
        self.assertEqual(screening["quality_gate"]["usable_count"], 4)
        self.assertFalse(screening["quality_gate"]["passed"])
        db.recovery[4]["data"].update(screening=screening, sources=candidates)

        review = db.review()
        preview = PostgresTaskQueue(Connection(db)).reviewed_source_recovery(review)
        submitted = PostgresTaskQueue(Connection(db)).reviewed_source_recovery(
            review, apply=True, expected_preview_sha256=preview["preview_sha256"],
        )
        payload = db.jobs[FIX_KEY][2]
        self.assertEqual(payload["source_query_review"]["queries"], REVIEWED_QUERIES)
        self.assertEqual(payload["source_query_review"]["preview_sha256"], submitted["preview_sha256"])
        self.assertEqual(payload["search"]["queries"], initial_queries + first_extras + recovery_extras)
        job = {"task_id": TASK, "job_key": FIX_KEY, "stage": "P3", "payload": payload}
        duplicate = {**first, "source": "PubMed", "source_id": "PMID:900001", "pmid": "900001"}
        workflow = ScreeningModel()
        with patch.dict("os.environ", {"PATSNAP_API_KEY": "test-fixture"}), \
             patch("retrieval.search_pubmed", side_effect=[
                 [duplicate, record(5)], [record(n) for n in range(6, usable_count + 1)],
             ]) as pubmed, \
             patch("retrieval.search_europe_pmc", return_value=[]) as europe_pmc, \
             patch("retrieval.search_crossref", return_value=[]) as crossref, \
             patch("retrieval.search_patsnap_literature") as provider_patsnap, \
             patch("research_sources.search_patsnap_literature") as supplemental_patsnap, \
             patch("research_sources.search_europe_pmc") as enrichment:
            result = _stage_result(_dispatch(workflow, job, Path(".")))
        expected_calls = [call(query, 4) for query in REVIEWED_QUERIES]
        for provider in (pubmed, europe_pmc, crossref):
            self.assertEqual(provider.call_args_list, expected_calls)
        for unused in (provider_patsnap, supplemental_patsnap, enrichment):
            unused.assert_not_called()
        self.assertEqual(workflow.batches, [[f"FIXTURE-{n}" for n in range(5, usable_count + 1)]])
        self.assertEqual(result["data"]["retrieval"]["queries"], payload["search"]["queries"] + REVIEWED_QUERIES)
        final_sources = result["data"]["sources"]
        final_ids = {item["source_id"] for item in final_sources}
        self.assertEqual(final_ids, {f"FIXTURE-{n}" for n in range(1, usable_count + 1)})
        self.assertEqual(result["data"]["screening"]["quality_gate"]["usable_count"], usable_count)

        queue = Queue()
        if usable_count == 7:
            self.assertFalse(result["data"]["screening"]["quality_gate"]["passed"])
            with self.assertRaisesRegex(RuntimeError, "来源质量门未通过"):
                advance(queue, job, result, root=Path("."))
            self.assertEqual(queue.enqueued, [])
            return
        self.assertTrue(result["data"]["screening"]["quality_gate"]["passed"])
        self.assertEqual(advance(queue, job, result, root=Path(".")), "P4")
        self.assertEqual({entry["payload"]["source_record"]["source_id"] for entry in queue.enqueued}, final_ids)
        queue.jobs = {
            "P1": [{"status": "succeeded", "result": {"data": payload["intent"]}}],
            "P2": [{"status": "succeeded", "result": {"data": legacy_plan}}],
            "P3": [
                {"job_key": "P3:screen", "status": "succeeded", "result": db.original[4]},
                {"job_key": "P3:screen:supplement:1", "status": "succeeded", "result": db.recovery[4]},
                {**job, "status": "succeeded", "result": result},
            ],
            "P4": [
                {**entry, "status": "succeeded", "result": {"data": {
                    "source_id": entry["payload"]["source_record"]["source_id"],
                    "evidence_records": [{"evidence_id": f"EV-{n}",
                                          "source_id": entry["payload"]["source_record"]["source_id"]}],
                }}}
                for n, entry in enumerate(queue.enqueued, 1)
            ],
        }
        self.assertEqual(advance(queue, queue.enqueued[-1], {"data": {}}, root=Path(".")), "P5")
        next_payload = queue.enqueued[-1]["payload"]
        self.assertEqual(next_payload["sources"], final_sources)
        self.assertEqual({item["source_id"] for item in next_payload["evidence"]}, final_ids)

    def test_new_open_source_can_repair_a_full_fast_selection(self):
        initial = merge_source_records([record(n) for n in range(2, 10)])
        extra = {**record(10), "access": "full_text", "full_text": "New full text"}
        workflow = ScreeningModel()
        screening, _, _, _ = screen_sources_with_quality(
            workflow, TOPIC, PLAN, initial, environ={},
            search_fn=lambda query, **opts: {"query": query, "records": [extra], "errors": []},
        )
        self.assertEqual(workflow.batches[1], ["FIXTURE-10"])
        self.assertTrue(screening["quality_gate"]["passed"])
        self.assertIn("FIXTURE-10", screening["quality_gate"]["usable_source_ids"])
        self.assertEqual(screening["summary"]["keep_count"], 8)

    def test_known_pmid_from_new_provider_keeps_checkpoint_id(self):
        first = {**record(2), "source": "Crossref", "doi": "10.0000/test-fixture"}
        copy = {**first, "source": "PubMed", "source_id": "PMID:42"}
        workflow = ScreeningModel()
        screening, _, sources, _ = screen_sources_with_quality(
            workflow, TOPIC, PLAN, merge_source_records([first]), environ={},
            search_fn=lambda query, **opts: {"query": query, "records": [copy], "errors": []},
        )
        self.assertEqual(workflow.batches, [["FIXTURE-2"]])
        self.assertEqual(sources[0]["source_id"], "FIXTURE-2")
        self.assertEqual(set(sources[0]["also_found_in"]), {"Crossref", "PubMed"})
        self.assertEqual(screening["decisions"][0]["source_id"], "FIXTURE-2")

    def test_recovery_reuses_saved_screening_without_overwriting_checkpoint(self):
        sources = merge_source_records([record(n) for n in range(1, 4)])
        prior, _ = ScreeningModel().screen_sources(TOPIC, PLAN, sources, "fast")
        prior["full_text_enrichment"] = {
            "lookups": 0, "publisher_lookups": 0, "enriched_source_ids": [], "errors": [],
        }
        snapshot = deepcopy(prior)
        workflow = ScreeningModel()
        screening, usage, _, _ = screen_sources_with_quality(
            workflow, TOPIC, PLAN, sources, environ={}, prior_screening=prior,
            search_fn=lambda query, **opts: {"query": query, "records": [
                record(n) for n in range(4, 9)
            ], "errors": []},
        )
        self.assertEqual(workflow.batches, [[f"FIXTURE-{n}" for n in range(4, 9)]])
        self.assertEqual(usage["total_tokens"], 5)
        self.assertEqual(prior, snapshot)
        self.assertTrue(screening["quality_gate"]["passed"])

    def test_full_old_candidate_pool_leaves_room_for_new_recovery_sources(self):
        sources = merge_source_records([record(n) for n in range(1, 31)])
        prior, _ = ScreeningModel().screen_sources(TOPIC, PLAN, sources, "fast")
        for item in prior["decisions"][3:]:
            item.update(status="drop", question_ids=[])
        prior["summary"].update(keep_count=3, drop_count=27)
        workflow = ScreeningModel()
        screening, _, final, _ = screen_sources_with_quality(
            workflow, TOPIC, PLAN, sources, environ={}, prior_screening=prior,
            search_fn=lambda query, **opts: {"query": query,
                "records": [record(n) for n in range(31, 36)], "errors": []},
        )
        self.assertEqual(len(final), 30)
        self.assertEqual(workflow.batches, [[f"FIXTURE-{n}" for n in range(31, 36)]])
        self.assertTrue(screening["quality_gate"]["passed"])
