import contextlib
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import getpass
import io
import json
import os
from pathlib import Path
import tempfile
from threading import Lock
import unittest
import warnings
from unittest.mock import Mock, patch

from production_task_queue import (
    FreeEntitlementUnavailable,
    PostgresTaskQueue,
    TaskNotRetryable,
    source_snapshot_sha256,
)
from scripts import recover_reviewed_sources as cli


TASK = "TASK-a1b2c3d4e5f6"
OWNER = "00000000-0000-0000-0000-000000000001"
INITIAL_SCREEN = "00000000-0000-0000-0000-000000000002"
FAILED_RECOVERY = "00000000-0000-0000-0000-000000000003"
FIRST_KEY = "P3:screen:supplement:1"
FIX_KEY = "P3:screen:supplement:2"
PLAN = {"search_concepts": {"m1": ["leaf area morphology"], "m2": ["image segmentation"]}}
SOURCES = [{"source_id": "PMID:167", "abstract": "Leaf area metrics."}]
INITIAL_QUERIES = ["leaf area morphology", "image segmentation", "Patsnap: leaf surface"]
FIRST_EXTRAS = ["visual trial substrate", "leaf length estimation"]
RECOVERY_EXTRAS = ["image threshold calibration", "sample size estimate"]
REVIEWED_QUERIES = ['"leaf area" AND segmentation', '"leaf surface" AND calibration']


def checked_job(job_id, key, payload, result, *, transition_error=None):
    return (job_id, key, "succeeded", payload, result, "done", transition_error)


class Database:
    """Exercise queued state and transaction ownership without a live DB."""

    def __init__(self, *, plan=PLAN, initial_queries=INITIAL_QUERIES,
                 first_extras=FIRST_EXTRAS, recovery_extras=RECOVERY_EXTRAS):
        self.lock = Lock()
        self.task = (OWNER, "叶面积图像测量", "fast", "failed", "P3")
        self.jobs = {}
        self.p4_exists = False
        self.entitlement = ("available", None)
        self.plan = deepcopy(plan)
        self.initial_queries = list(initial_queries)
        first_round_history = self.initial_queries + first_extras
        p3_payload = {"topic": self.task[1], "tier": "fast", "plan": deepcopy(self.plan), "mode": "screen",
                      "intent": {"normalized_topic": self.task[1]},
                      "search": {"queries": self.initial_queries, "errors": []}}
        self.original = checked_job(INITIAL_SCREEN, "P3:screen", p3_payload, {
            "data": {"retrieval": {"queries": ["previous"] + first_extras}},
        })
        recovered_payload = {
            **p3_payload, "source_recovery_round": 1, "source_checkpoint_job_id": INITIAL_SCREEN,
            "search": {"queries": first_round_history, "errors": []},
        }
        self.recovery = checked_job(FAILED_RECOVERY, FIRST_KEY, recovered_payload, {
            "data": {
                "sources": SOURCES,
                "screening": {"quality_gate": {"passed": False, "usable_count": 4}, "decisions": []},
                "retrieval": {"queries": first_round_history + recovery_extras},
            },
        }, transition_error="来源质量门未通过")

    def review(self):
        return {
            "version": 1, "task_id": TASK, "plan_sha256": source_snapshot_sha256(self.plan),
            "checkpoint": {
                "job_id": FAILED_RECOVERY, "job_key": FIRST_KEY,
                "payload_sha256": source_snapshot_sha256(self.recovery[3]),
                "result_sha256": source_snapshot_sha256(self.recovery[4]),
            },
            "anchors": ["leaf area", "leaf surface"],
            "queries": list(REVIEWED_QUERIES), "reason": "旧补检使用方法词，已重新核对范围。",
        }

    def rows(self):
        inserted = [
            (job_id, key, status, payload, None, "not_ready", None)
            for key, (job_id, status, payload) in self.jobs.items()
        ]
        return inserted + [self.recovery, self.original,
                checked_job("initial", "P3:retrieve", {}, {"data": {"queries": self.initial_queries}}),
                checked_job("plan", "P2", {}, {"data": deepcopy(self.plan)})]


class Connection:
    def __init__(self, database):
        self.database = database
        self.calls = []
        self.result = None
        self.commits = 0
        self.rollbacks = 0
        self.read_only = False
        self.locked = False
        self.original = None

    def cursor(self):
        return self

    def execute(self, sql, params):
        sql = " ".join(sql.split())
        self.calls.append((sql, params))
        db = self.database
        self.result = None
        if sql.startswith("SET TRANSACTION"):
            self.read_only = "READ ONLY" in sql
        elif sql.startswith("SELECT user_id,topic,tier,status,current_stage"):
            if "FOR UPDATE" in sql:
                db.lock.acquire()
                self.locked = True
                self.original = deepcopy((db.task, db.jobs, db.entitlement))
            self.result = db.task
        elif sql.startswith("SELECT job_id,status,payload"):
            self.result = db.jobs.get(params[1])
        elif sql.startswith("SELECT EXISTS"):
            self.result = (db.p4_exists,)
        elif sql.startswith("SELECT job_id,job_key,status,payload"):
            self.result = db.rows()
        elif sql.startswith("SELECT state,task_id FROM free_entitlements"):
            self.result = db.entitlement
        else:
            if self.read_only or not self.locked:
                raise AssertionError("write without a locked write transaction")
            if sql.startswith("UPDATE free_entitlements"):
                db.entitlement = ("reserved", params[0])
            elif sql.startswith("INSERT INTO research_task_jobs"):
                job_id, _, job_key, _, payload = params
                if job_key not in db.jobs:
                    db.jobs[job_key] = (job_id, "pending", json.loads(payload))
                    self.result = (job_id,)
            elif sql.startswith("UPDATE research_tasks") and "RETURNING task_id" in sql:
                self.result = (TASK,)
                db.task = (*db.task[:3], "queued", "P3")
            elif not sql.startswith("UPDATE research_tasks SET status='queued',current_stage"):
                raise AssertionError(sql)

    def fetchone(self):
        return self.result

    def fetchall(self):
        return self.result

    def commit(self):
        self.commits += 1
        self._unlock()

    def rollback(self):
        self.rollbacks += 1
        if self.locked:
            self.database.task, self.database.jobs, self.database.entitlement = self.original
        self._unlock()

    def _unlock(self):
        if self.locked:
            self.database.lock.release()
            self.locked = False


class ReviewedSourceRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()

    def run_recovery(self, review=None, *, owner_ids=(), **options):
        connection = Connection(self.db)
        queue = PostgresTaskQueue(connection, owner_unlimited_fast_user_ids=owner_ids)
        result = queue.reviewed_source_recovery(review or self.db.review(), **options)
        return result, connection

    def test_preview_keeps_observed_queries_and_is_read_only(self):
        self.db.recovery[3]["search"]["queries"] = INITIAL_QUERIES + FIRST_EXTRAS + ["legacy speculative query"]
        review = self.db.review()
        result, connection = self.run_recovery(review)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["previous_queries"],
                         INITIAL_QUERIES + FIRST_EXTRAS + ["legacy speculative query"] + RECOVERY_EXTRAS)
        self.assertEqual(result["uncertain_queries"], ["legacy speculative query"])
        self.assertEqual(result["entitlement_mode"], "reserve_available")
        self.assertTrue(connection.read_only)
        self.assertFalse(any("FOR UPDATE" in sql for sql, _ in connection.calls))
        self.assertEqual((connection.commits, connection.rollbacks), (0, 1))
        self.assertEqual(self.db.jobs, {})

    def test_inspect_returns_review_inputs_without_writing_or_exposing_snapshots(self):
        connection = Connection(self.db)
        result = PostgresTaskQueue(connection).inspect_source_checkpoint(TASK)
        review = self.db.review()
        self.assertEqual(result["plan_sha256"], review["plan_sha256"])
        self.assertEqual(result["checkpoint"], review["checkpoint"])
        self.assertEqual(result["previous_queries"], INITIAL_QUERIES + FIRST_EXTRAS + RECOVERY_EXTRAS)
        self.assertEqual(result["owner_user_id"], OWNER)
        self.assertIsNone(result["existing_recovery_job_key"])
        for field in ("email", "plan", "sources", "payload", "result", "dsn"):
            self.assertNotIn(field, result)
        self.assertTrue(connection.read_only)
        self.assertFalse(any("FOR UPDATE" in sql for sql, _ in connection.calls))
        self.assertEqual((connection.commits, connection.rollbacks), (0, 1))

    def test_apply_creates_one_normal_screen_job_and_preserves_all_checkpoints(self):
        old_jobs = deepcopy(self.db.rows())
        review = self.db.review()
        preview, _ = self.run_recovery(review)
        result, connection = self.run_recovery(
            review, apply=True, expected_preview_sha256=preview["preview_sha256"],
        )
        self.assertEqual(result["status"], "queued")
        self.assertEqual(connection.commits, 1)
        self.assertIn("FOR UPDATE", connection.calls[0][0])
        self.assertEqual(list(self.db.jobs), [FIX_KEY])
        payload = self.db.jobs[FIX_KEY][2]
        self.assertEqual(payload["mode"], "screen")
        self.assertEqual(payload["source_recovery_round"], 2)
        self.assertEqual(payload["source_checkpoint_job_id"], FAILED_RECOVERY)
        self.assertEqual(payload["sources"], SOURCES)
        self.assertEqual(payload["prior_screening"], self.db.recovery[4]["data"]["screening"])
        self.assertEqual(payload["search"]["queries"], INITIAL_QUERIES + FIRST_EXTRAS + RECOVERY_EXTRAS)
        self.assertEqual(payload["source_query_review"]["queries"], REVIEWED_QUERIES)
        self.assertEqual(payload["source_query_review"]["checkpoint"], review["checkpoint"])
        self.assertEqual(self.db.entitlement, ("reserved", TASK))
        self.assertEqual([row for row in self.db.rows() if row[1] != FIX_KEY], old_jobs)
        inspection = PostgresTaskQueue(Connection(self.db)).inspect_source_checkpoint(TASK)
        self.assertEqual(inspection["existing_recovery_job_key"], FIX_KEY)
        self.assertEqual(inspection["checkpoint"], review["checkpoint"])

    def test_repeated_apply_after_progress_reports_existing_job(self):
        preview, _ = self.run_recovery()
        expected = preview["preview_sha256"]
        result, _ = self.run_recovery(apply=True, expected_preview_sha256=expected)
        self.db.task = (*self.db.task[:3], "running", "P4")
        self.db.p4_exists = True
        existing, _ = self.run_recovery(apply=True, expected_preview_sha256=expected)
        self.assertEqual((existing["status"], existing["job_id"]), ("already_enqueued", result["job_id"]))
        conflicting = self.db.review()
        conflicting["reason"] = "另一次审阅。"
        with self.assertRaisesRegex(TaskNotRetryable, "不同"):
            self.run_recovery(conflicting, apply=True, expected_preview_sha256=expected)

    def test_concurrent_apply_creates_one_job(self):
        preview, _ = self.run_recovery()
        review = self.db.review()
        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = [
                pool.submit(self.run_recovery, review, apply=True,
                            expected_preview_sha256=preview["preview_sha256"])
                for _ in range(2)
            ]
            results = [run.result(timeout=3)[0] for run in runs]
        self.assertEqual({result["status"] for result in results}, {"queued", "already_enqueued"})
        self.assertEqual(len({result["job_id"] for result in results}), 1)
        self.assertEqual(list(self.db.jobs), [FIX_KEY])

    def test_preview_change_rejects_apply_before_any_write(self):
        preview, _ = self.run_recovery()
        self.db.entitlement = ("reserved", TASK)
        with self.assertRaisesRegex(TaskNotRetryable, "预检已变化"):
            self.run_recovery(apply=True, expected_preview_sha256=preview["preview_sha256"])
        self.assertEqual(self.db.jobs, {})

    def test_rejects_conflicting_p2_or_p3_snapshot(self):
        for field in ("plan_sha256", "payload_sha256", "result_sha256", "job_id"):
            with self.subTest(field=field):
                review = self.db.review()
                if field == "plan_sha256":
                    review[field] = "0" * 64
                elif field == "job_id":
                    review["checkpoint"][field] = INITIAL_SCREEN
                else:
                    review["checkpoint"][field] = "0" * 64
                with self.assertRaises(TaskNotRetryable):
                    self.run_recovery(review)
        self.assertEqual(self.db.jobs, {})

    def test_rejects_gate_already_passed_p4_and_wrong_round(self):
        self.db.p4_exists = True
        with self.assertRaisesRegex(TaskNotRetryable, "P4"):
            self.run_recovery()
        self.db.p4_exists = False
        quality = self.db.recovery[4]["data"]["screening"]["quality_gate"]
        quality["passed"] = True
        with self.assertRaisesRegex(TaskNotRetryable, "质量结果"):
            self.run_recovery()
        quality["passed"] = False
        for round_number in (0, 2):
            with self.subTest(round_number=round_number):
                self.db.recovery[3]["source_recovery_round"] = round_number
                with self.assertRaisesRegex(TaskNotRetryable, "第一轮"):
                    self.run_recovery()

    def test_rejects_duplicate_and_unanchored_queries(self):
        review = self.db.review()
        review["queries"] = ["LEAF AREA  morphology"]
        with self.assertRaisesRegex(TaskNotRetryable, "已执行"):
            self.run_recovery(review)
        review["queries"] = ["leaflet area"]
        with self.assertRaisesRegex(ValueError, "主题锚"):
            self.run_recovery(review)
        review["queries"] = []
        with self.assertRaisesRegex(ValueError, "一至两条"):
            self.run_recovery(review)

    def test_rejects_missing_history_or_no_old_anchor_failure(self):
        retrieval = self.db.recovery[4]["data"]["retrieval"]
        retrieval["queries"] = INITIAL_QUERIES + FIRST_EXTRAS + ['"leaf surface" AND image analysis']
        with self.assertRaisesRegex(TaskNotRetryable, "旧检索器"):
            self.run_recovery()
        del retrieval["queries"]
        with self.assertRaisesRegex(TaskNotRetryable, "检索记录"):
            self.run_recovery()

    def test_entitlement_cannot_be_bypassed_by_missing_wrong_owner_or_deep_tier(self):
        self.db.entitlement = None
        with self.assertRaises(FreeEntitlementUnavailable):
            self.run_recovery()
        with self.assertRaises(FreeEntitlementUnavailable):
            self.run_recovery(owner_ids=[FAILED_RECOVERY])
        result, _ = self.run_recovery(owner_ids=[OWNER])
        self.assertEqual(result["entitlement_mode"], "owner_unlimited_fast")
        self.db.task = (*self.db.task[:2], "deep", *self.db.task[3:])
        with self.assertRaises(FreeEntitlementUnavailable):
            self.run_recovery(owner_ids=[OWNER])


class RecoverReviewedSourcesCLITests(unittest.TestCase):
    def test_prompt_reads_hidden_dsn(self):
        secret = "postgresql://nobody:prompt-secret@invalid.example/db"
        with patch.dict(os.environ, {}, clear=True), patch.object(cli.sys.stdin, "isatty", return_value=True), \
                patch.object(cli.getpass, "getpass", return_value=secret) as prompt:
            self.assertEqual(cli._read_dsn(from_prompt=True), secret)
        prompt.assert_called_once_with("Neon DSN: ")

    def test_prompt_rejects_non_tty_without_reading(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(cli.sys.stdin, "isatty", return_value=False), \
                patch.object(cli.getpass, "getpass") as prompt:
            with self.assertRaisesRegex(ValueError, "交互式终端"):
                cli._read_dsn(from_prompt=True)
        prompt.assert_not_called()

    def test_prompt_rejects_getpass_warning_instead_of_fallback(self):
        secret = "postgresql://nobody:warning-secret@invalid.example/db"
        fallback_input = Mock(return_value=secret)

        def warning_prompt(_):
            warnings.warn("echo may be visible", getpass.GetPassWarning)
            return fallback_input()

        with patch.dict(os.environ, {}, clear=True), patch.object(cli.sys.stdin, "isatty", return_value=True), \
                patch.object(cli.getpass, "getpass", side_effect=warning_prompt):
            with self.assertRaisesRegex(ValueError, "无回显"):
                cli._read_dsn(from_prompt=True)
        fallback_input.assert_not_called()

    def test_prompt_rejects_environment_source_conflict(self):
        secret = "postgresql://nobody:env-secret@invalid.example/db"
        with patch.dict(os.environ, {cli._DSN_ENV: secret}), patch.object(cli.getpass, "getpass") as prompt:
            with self.assertRaisesRegex(ValueError, "环境变量"):
                cli._read_dsn(from_prompt=True)
        prompt.assert_not_called()

    def test_cli_rejects_stdin_and_prompt_together(self):
        with self.assertRaises(SystemExit) as result:
            cli.main(["--inspect-task", TASK, "--dsn-stdin", "--dsn-prompt"])
        self.assertEqual(result.exception.code, 2)

    def test_existing_environment_and_stdin_sources_still_work(self):
        env_secret = "postgresql://nobody:env-secret@invalid.example/db"
        with patch.dict(os.environ, {cli._DSN_ENV: env_secret}):
            self.assertEqual(cli._read_dsn(), env_secret)
        stdin_secret = "postgresql://nobody:stdin-secret@invalid.example/db"
        with patch.dict(os.environ, {}, clear=True), patch.object(cli.sys.stdin, "isatty", return_value=False), \
                patch.object(cli.sys.stdin, "readline", return_value=stdin_secret + "\n"):
            self.assertEqual(cli._read_dsn(from_stdin=True), stdin_secret)

    def test_connection_errors_omit_credentials_and_input(self):
        review = Database().review()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "review.json"
            path.write_text(json.dumps(review))
            error = io.StringIO()
            secret = "postgresql://nobody:example-secret@invalid.example/db"
            with patch.dict(os.environ, {cli._DSN_ENV: secret}), patch.object(
                cli, "_connect", side_effect=ValueError(secret),
            ) as connect, contextlib.redirect_stderr(error):
                self.assertEqual(cli.main(["--review", str(path)]), 1)
            connect.assert_called_once_with(secret)
            self.assertIn("ValueError", error.getvalue())
            self.assertNotIn(secret, error.getvalue())

    def test_apply_without_preview_never_loads_a_connection(self):
        with patch.object(cli, "_connect") as connect, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as result:
                cli.main(["--review", "unused.json", "--apply"])
        self.assertEqual(result.exception.code, 2)
        connect.assert_not_called()

    def test_inspect_mode_is_read_only_and_rejects_apply_parameters(self):
        connection = Connection(Database())
        stdout = io.StringIO()
        with patch.dict(os.environ, {cli._DSN_ENV: "postgresql://example.invalid/db"}), patch.object(
            cli, "_connect", return_value=connection,
        ) as connect, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            for extra in (["--apply"], ["--expect-preview-sha256", "0" * 64], ["--review", "unused"]):
                with self.subTest(extra=extra), self.assertRaises(SystemExit):
                    cli.main(["--inspect-task", TASK, *extra])
            connect.assert_not_called()
            self.assertEqual(cli.main(["--inspect-task", TASK]), 0)
        self.assertEqual(json.loads(stdout.getvalue())["task_id"], TASK)
        self.assertTrue(connection.read_only)
        self.assertFalse(connection.commits)


if __name__ == "__main__":
    unittest.main()
