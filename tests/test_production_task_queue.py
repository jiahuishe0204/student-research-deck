import json
import unittest
from datetime import datetime, timezone

from production_task_queue import FreeEntitlementUnavailable, PostgresTaskQueue, TaskNotRetryable


class Cursor:
    def __init__(self, rows):
        self.rows = iter(rows)
        self.calls = []

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchone(self):
        return next(self.rows)

    def fetchall(self):
        return list(self.rows)


class Connection:
    def __init__(self, rows):
        self.cursor_value = Cursor(rows)
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self.cursor_value

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class ProductionTaskQueueTests(unittest.TestCase):
    def test_create_task_reserves_entitlement_and_enqueues_p1_atomically(self):
        connection = Connection([("available",)])
        task = PostgresTaskQueue(connection).create_task(user_id="u1", topic="CRISPR diagnostics", tier="fast")
        statements = [sql for sql, _ in connection.cursor_value.calls]
        self.assertEqual(task["current_stage"], "P1")
        self.assertTrue(any("FOR UPDATE" in sql for sql in statements))
        self.assertTrue(any("INSERT INTO research_tasks" in sql for sql in statements))
        self.assertTrue(any("INSERT INTO research_task_jobs" in sql for sql in statements))
        self.assertEqual(connection.commits, 1)

    def test_owner_fast_lane_skips_one_time_entitlement_without_mutating_it(self):
        connection = Connection([])
        task = PostgresTaskQueue(
            connection, owner_unlimited_fast_user_ids={"owner-user"}
        ).create_task(user_id="owner-user", topic="CRISPR diagnostics", tier="fast")
        statements = [sql for sql, _ in connection.cursor_value.calls]
        self.assertEqual(task["status"], "queued")
        self.assertFalse(any("free_entitlements" in sql for sql in statements))
        self.assertEqual(connection.commits, 1)

    def test_owner_lane_does_not_bypass_deep_tier_entitlement(self):
        connection = Connection([("consumed",)])
        with self.assertRaises(FreeEntitlementUnavailable):
            PostgresTaskQueue(
                connection, owner_unlimited_fast_user_ids={"owner-user"}
            ).create_task(user_id="owner-user", topic="CRISPR diagnostics", tier="deep")
        self.assertEqual(connection.rollbacks, 1)

    def test_owner_fast_lane_can_retry_without_claiming_existing_entitlement(self):
        connection = Connection([("failed", "P2", "fast"),
                                 ("job-1", "permanent_failed", {}, None)])
        result = PostgresTaskQueue(
            connection, owner_unlimited_fast_user_ids={"owner-user"}
        ).retry_failed_task(user_id="owner-user", task_id="TASK-1")
        statements = [sql for sql, _ in connection.cursor_value.calls]
        self.assertEqual(result["status"], "queued")
        self.assertFalse(any("free_entitlements" in sql for sql, _ in connection.cursor_value.calls))
        self.assertEqual(connection.commits, 1)

    def test_retry_failed_transition_preserves_saved_result(self):
        connection = Connection([
            ("failed", "P3", "fast"),
            ("job-p3-screen", "succeeded", {}, {"data": {"screening": {"quality_gate": {"passed": True}}}}),
        ])
        result = PostgresTaskQueue(
            connection, owner_unlimited_fast_user_ids={"owner-user"}
        ).retry_failed_task(user_id="owner-user", task_id="TASK-1")
        statements = [sql for sql, _ in connection.cursor_value.calls]
        transition_update = next(sql for sql in statements if "transition_status='pending'" in sql)

        self.assertEqual(result, {"task_id": "TASK-1", "status": "queued", "current_stage": "P3"})
        self.assertIn("status='succeeded' AND transition_status='done'", transition_update)
        self.assertIn("transition_error IS NOT NULL", transition_update)
        self.assertNotIn("result=NULL", transition_update)
        self.assertFalse(any("SET status='pending',attempt=0,result=NULL" in sql for sql in statements))
        self.assertEqual(connection.commits, 1)

    def test_create_task_without_entitlement_fails_without_partial_write(self):
        connection = Connection([None])
        with self.assertRaises(FreeEntitlementUnavailable):
            PostgresTaskQueue(connection).create_task(user_id="u1", topic="CRISPR diagnostics", tier="fast")
        self.assertEqual(connection.rollbacks, 1)

    def test_confirmed_intent_seeds_completed_p1_without_pending_model_job(self):
        connection = Connection([("available",)])
        intent = {"domain": "生命科学", "normalized_topic": "CRISPR diagnostics", "scope_hint": "检测机制",
                  "tier": "fast", "assumptions": [], "topic_breadth": "focused",
                  "direction_options": [], "need_clarification": False,
                  "clarification_question": "", "confirmation_text": "研究检测机制"}
        PostgresTaskQueue(connection).create_task(user_id="u1", topic="CRISPR diagnostics",
                                              tier="fast", confirmed_intent=intent)
        job = next((sql, params) for sql, params in connection.cursor_value.calls
                   if "INSERT INTO research_task_jobs" in sql)
        self.assertIn("'succeeded'", job[0])
        self.assertNotIn("'pending'", job[0])
        self.assertEqual(__import__("json").loads(job[1][-1])["data"], intent)
        self.assertEqual(connection.commits, 1)

    def test_seeded_p1_rejects_tier_mismatch_before_entitlement_write(self):
        connection = Connection([("available",)])
        intent = {"domain": "生命科学", "normalized_topic": "CRISPR diagnostics", "scope_hint": "检测机制",
                  "tier": "deep", "assumptions": [], "topic_breadth": "focused",
                  "direction_options": [], "need_clarification": False,
                  "clarification_question": "", "confirmation_text": "研究检测机制"}
        with self.assertRaises(ValueError):
            PostgresTaskQueue(connection).create_task(user_id="u1", topic="CRISPR diagnostics",
                                                  tier="fast", confirmed_intent=intent)
        self.assertEqual(connection.cursor_value.calls, [])

    def test_claim_uses_skip_locked_and_returns_fencing_token(self):
        connection = Connection([("j1", "TASK-1", "P1", "P1", 1, {"topic": "x", "tier": "fast"})])
        job = PostgresTaskQueue(connection).claim_next()
        self.assertEqual(job["job_id"], "j1")
        self.assertTrue(job["lease_token"])
        self.assertIn("FOR UPDATE SKIP LOCKED", connection.cursor_value.calls[0][0])

    def test_finish_requires_current_unexpired_lease(self):
        connection = Connection([("TASK-1",)])
        queue = PostgresTaskQueue(connection)
        self.assertTrue(queue.finish({"job_id": "j1", "lease_token": "current"}, result={"ok": True}))
        sql, params = connection.cursor_value.calls[0]
        self.assertIn("lease_token=%s", sql)
        self.assertIn("lease_until>=CURRENT_TIMESTAMP", sql)
        self.assertIn("transition_status", sql)
        self.assertEqual(params[-1], "current")

    def test_claim_transition_never_reclaims_model_work(self):
        connection = Connection([("j1", "TASK-1", "P2", "P2", 1, {"topic": "x"},
                                  {"data": {"plan": True}}, 1)])
        job = PostgresTaskQueue(connection).claim_transition()
        sql = connection.cursor_value.calls[0][0]
        self.assertIn("status='succeeded'", sql)
        self.assertIn("transition_status IN ('pending','running')", sql)
        self.assertIn("lease_until<CURRENT_TIMESTAMP", sql)
        self.assertEqual(job["result"]["data"], {"plan": True})

    def test_third_transition_failure_refunds_entitlement(self):
        connection = Connection([("TASK-1",)])
        job = {"job_id": "j1", "lease_token": "lease", "transition_attempt": 3}
        self.assertTrue(PostgresTaskQueue(connection).finish_transition(job, error_code="RuntimeError"))
        statements = [sql for sql, _ in connection.cursor_value.calls]
        self.assertTrue(any("status='failed'" in sql for sql in statements))
        self.assertTrue(any("state='available'" in sql for sql in statements))

    def test_retry_failed_task_requeues_only_the_failed_checkpoint(self):
        connection = Connection([
            ("failed", "P6", "fast"), ("job-p6", "permanent_failed", {}, None), ("available", None),
        ])
        result = PostgresTaskQueue(connection).retry_failed_task(user_id="u1", task_id="TASK-1")
        self.assertEqual(result, {"task_id": "TASK-1", "status": "queued", "current_stage": "P6"})
        statements = [sql for sql, _ in connection.cursor_value.calls]
        self.assertTrue(any("user_id=%s FOR UPDATE" in sql for sql in statements))
        self.assertTrue(any("status='permanent_failed'" in sql for sql in statements))
        self.assertTrue(any("status='pending',attempt=0" in sql for sql in statements))
        self.assertTrue(any("state='reserved'" in sql for sql in statements))
        self.assertEqual(connection.commits, 1)

    def test_retry_failed_task_rejects_a_nonfailed_task(self):
        connection = Connection([("running", "P6", "fast")])
        with self.assertRaises(TaskNotRetryable):
            PostgresTaskQueue(connection).retry_failed_task(user_id="u1", task_id="TASK-1")
        self.assertEqual(connection.rollbacks, 1)

    def test_retry_p3_quality_checkpoint_adds_a_same_task_pending_job(self):
        payload = {"topic": "cell counting", "tier": "fast", "plan": {"questions": []},
                   "intent": {"confirmed": True},
                   "sources": [{"source_id": "old"}], "search": {"queries": ["initial"]}}
        checkpoint = {"data": {"sources": [{"source_id": "retained"}],
                               "screening": {"quality_gate": {"passed": False}},
                               "retrieval": {"queries": ["previous", "additional"], "errors": []}}}
        connection = Connection([
            ("failed", "P3", "fast"), ("checkpoint", "succeeded", payload, checkpoint),
            ("available", None), ("new-job",),
        ])

        result = PostgresTaskQueue(connection).retry_failed_task(user_id="u1", task_id="TASK-1")

        self.assertEqual(result, {"task_id": "TASK-1", "status": "queued", "current_stage": "P3"})
        calls = connection.cursor_value.calls
        sql, params = next((sql, params) for sql, params in calls if "INSERT INTO research_task_jobs" in sql)
        self.assertIn("'pending'", sql)
        self.assertEqual(params[1:4], ("TASK-1", "P3:screen:supplement:1", "P3"))
        recovery = json.loads(params[4])
        self.assertEqual(recovery, {
            **payload, "mode": "screen", "source_recovery_round": 1,
            "source_checkpoint_job_id": "checkpoint", "sources": checkpoint["data"]["sources"],
            "prior_screening": checkpoint["data"]["screening"],
            "search": {"queries": ["initial", "additional"], "errors": []},
        })
        self.assertFalse(any("UPDATE research_task_jobs" in sql for sql, _ in calls))
        self.assertTrue(any("state='reserved'" in sql for sql, _ in calls))
        self.assertEqual(connection.commits, 1)

    def test_retry_p3_quality_checkpoint_recovers_legacy_query_history(self):
        payload = {
            "topic": "cell counting", "search": {"queries": ["counting alternate"]},
            "plan": {"search_concepts": {
                "first": ["counting", "counting alternate"],
                "second": ["imaging", "imaging alternate"],
                "third": ["microscopy", "microscopy alternate"],
            }},
        }
        checkpoint = {"data": {"sources": [], "screening": {"quality_gate": {"passed": False}}}}
        connection = Connection([("failed", "P3", "fast"), ("checkpoint", "succeeded", payload, checkpoint),
                                 ("new-job",)])
        queue = PostgresTaskQueue(connection, owner_unlimited_fast_user_ids={"u1"})

        queue.retry_failed_task(user_id="u1", task_id="TASK-1")

        params = next(params for sql, params in connection.cursor_value.calls
                      if "INSERT INTO research_task_jobs" in sql)
        self.assertEqual(json.loads(params[-1])["search"]["queries"],
                         ["counting alternate", "imaging alternate", "microscopy alternate"])

    def test_retry_refuses_a_second_p3_recovery(self):
        checkpoint = {"data": {"sources": [], "screening": {"quality_gate": {"passed": False}}}}
        connection = Connection([("failed", "P3", "fast"),
                                 ("checkpoint", "succeeded", {"source_recovery_round": 1}, checkpoint)])

        with self.assertRaises(TaskNotRetryable):
            PostgresTaskQueue(connection).retry_failed_task(user_id="u1", task_id="TASK-1")

        self.assertEqual(len(connection.cursor_value.calls), 2)
        self.assertEqual((connection.commits, connection.rollbacks), (0, 1))

    def test_retry_p3_does_not_create_a_job_for_a_different_owner(self):
        connection = Connection([None])

        with self.assertRaises(LookupError):
            PostgresTaskQueue(connection).retry_failed_task(user_id="different-user", task_id="TASK-1")

        (sql, params), = connection.cursor_value.calls
        self.assertIn("user_id=%s FOR UPDATE", sql)
        self.assertEqual(params, ("TASK-1", "different-user"))
        self.assertEqual((connection.commits, connection.rollbacks), (0, 1))

    def test_retry_requeues_only_the_transition_after_other_successful_work(self):
        connection = Connection([
            ("failed", "P4", "fast"), ("checkpoint", "succeeded", {}, {"data": {"evidence": []}}),
            ("reserved", "TASK-1"),
        ])

        result = PostgresTaskQueue(connection).retry_failed_task(user_id="u1", task_id="TASK-1")

        self.assertEqual(result["current_stage"], "P4")
        sql, params = next((sql, params) for sql, params in connection.cursor_value.calls
                           if "UPDATE research_task_jobs" in sql)
        self.assertIn("transition_status='pending'", sql)
        self.assertIn("status='succeeded'", sql)
        self.assertNotIn("result=", sql)
        self.assertEqual(params, ("checkpoint",))
        self.assertEqual((connection.commits, connection.rollbacks), (1, 0))

    def test_progress_is_owner_scoped_and_returns_latest_stage_result(self):
        connection = Connection([("TASK-1", "CRISPR", "fast", "running", "P1",
                                  "created", "updated", {"normalized_topic": "CRISPR"})])
        progress = PostgresTaskQueue(connection).task_progress(user_id="u1", task_id="TASK-1")
        sql, params = connection.cursor_value.calls[0]
        self.assertIn("t.user_id=%s", sql)
        self.assertIn("status='succeeded'", sql)
        self.assertEqual(params, ("TASK-1", "u1"))
        self.assertEqual(progress["stage_result"]["normalized_topic"], "CRISPR")

    def test_continue_after_intent_enqueues_p2_once(self):
        connection = Connection([("Topic", "fast", "running", {"data": {"need_clarification": True}}), ("job-2",)])
        result = PostgresTaskQueue(connection).continue_after_intent(
            user_id="u1", task_id="TASK-1", clarification="机制方向")
        self.assertTrue(result["accepted"])
        statements = [sql for sql, _ in connection.cursor_value.calls]
        self.assertTrue(any("job_key='P1'" in sql for sql in statements))
        self.assertTrue(any("INSERT INTO research_task_jobs" in sql for sql in statements))

    def test_continue_rejects_missing_required_clarification(self):
        connection = Connection([("Topic", "fast", "running", {"data": {"need_clarification": True}})])
        with self.assertRaises(ValueError):
            PostgresTaskQueue(connection).continue_after_intent(
                user_id="u1", task_id="TASK-1", clarification="")
        self.assertEqual(connection.rollbacks, 1)

    def test_retry_failed_task_requeues_only_the_failed_checkpoint(self):
        connection = Connection([
            ("failed", "P6", "fast"), ("job-p6", "permanent_failed", {}, None), ("available", None),
        ])
        result = PostgresTaskQueue(connection).retry_failed_task(user_id="u1", task_id="TASK-1")
        self.assertEqual(result, {"task_id": "TASK-1", "status": "queued", "current_stage": "P6"})
        statements = [sql for sql, _ in connection.cursor_value.calls]
        self.assertTrue(any("user_id=%s FOR UPDATE" in sql for sql in statements))
        self.assertTrue(any("status='permanent_failed'" in sql for sql in statements))
        self.assertTrue(any("status='pending',attempt=0" in sql for sql in statements))
        self.assertTrue(any("state='reserved'" in sql for sql in statements))
        self.assertEqual(connection.commits, 1)

    def test_retry_failed_task_rejects_a_nonfailed_task(self):
        connection = Connection([("running", "P6", "fast")])
        with self.assertRaises(TaskNotRetryable):
            PostgresTaskQueue(connection).retry_failed_task(user_id="u1", task_id="TASK-1")
        self.assertEqual(connection.rollbacks, 1)

    def test_delivery_requires_owner_completed_p9_and_three_artifacts(self):
        expires = datetime(2026, 10, 31, tzinfo=timezone.utc)
        connection = Connection([
            ("Topic", "fast", {"data": {"final_report": {"markdown": "ok"}}}, "completed"),
            ("a1", "ppt_content", "application/json", expires),
            ("a2", "references", "application/json", expires),
            ("a3", "report", "text/markdown; charset=utf-8", expires),
        ])
        delivery = PostgresTaskQueue(connection).task_delivery(user_id="u1", task_id="TASK-1")
        self.assertEqual(len(delivery["artifacts"]), 3)
        self.assertIn("T", delivery["artifacts"][0]["expires_at"])
        self.assertIn("t.user_id=%s", connection.cursor_value.calls[0][0])
        self.assertNotIn("completion_status", delivery)

    def test_delivery_accepts_partial_completion(self):
        expires = datetime(2026, 10, 31, tzinfo=timezone.utc)
        connection = Connection([
            ("Topic", "fast", {"data": {"final_report": {"markdown": "partial ok"}}}, "partial"),
            ("a1", "ppt_content", "application/json", expires),
            ("a2", "references", "application/json", expires),
            ("a3", "report", "text/markdown; charset=utf-8", expires),
        ])
        delivery = PostgresTaskQueue(connection).task_delivery(user_id="u1", task_id="TASK-1")

        self.assertEqual(delivery["final_delivery"]["final_report"]["markdown"], "partial ok")
        self.assertIn("t.status IN ('completed','partial')", connection.cursor_value.calls[0][0])

    def test_delivery_exposes_scope_and_file_status_only_for_explicit_storyline_partial(self):
        from workflow_validation import P9_STORYLINE_OMITTED

        result = {"completion_status": "partial",
                  "omissions": [{"scope": "ppt_storyline", "claim_ids": ["CLM-0001"]}],
                  "change_log": [{"claim_id": "CLM-0001", "action": "withheld"}],
                  "final_ppt": {"storyline": P9_STORYLINE_OMITTED}}
        rows = [
            ("a1", "ppt_content", "application/json", None),
            ("a2", "references", "application/json", None),
            ("a3", "report", "text/markdown; charset=utf-8", None),
        ]
        connection = Connection([("Topic", "fast", {"data": result}, "partial"), *rows])
        delivery = PostgresTaskQueue(connection).task_delivery(user_id="u1", task_id="TASK-1")
        self.assertEqual(delivery["completion_status"], "partial")
        self.assertEqual(delivery["omissions"], result["omissions"])
        self.assertEqual({item["kind"]: item["content_status"] for item in delivery["artifacts"]},
                         {"report": "complete", "ppt_content": "partial", "references": "complete"})
        connection = Connection([("Topic", "fast", {"data": result}, "completed"), *rows])
        with self.assertRaisesRegex(RuntimeError, "状态"):
            PostgresTaskQueue(connection).task_delivery(user_id="u1", task_id="TASK-1")


if __name__ == "__main__":
    unittest.main()
