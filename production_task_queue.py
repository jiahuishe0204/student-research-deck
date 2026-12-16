"""PostgreSQL-backed production task creation and durable job queue."""

from __future__ import annotations

import hashlib
import json
import re
import uuid

from research_sources import _query_key, plan_search_queries
from workflow_validation import validate_intent


VALID_TIERS = frozenset({"fast", "deep"})
VALID_STAGES = frozenset("P%d" % number for number in range(1, 10))
_FIRST_SOURCE_RECOVERY_KEY = "P3:screen:supplement:1"
_REVIEWED_SOURCE_RECOVERY_KEY = "P3:screen:supplement:2"
_SHA256 = re.compile(r"[a-f0-9]{64}")


class FreeEntitlementUnavailable(Exception):
    """The verified user has no available first free delivery entitlement."""


class TaskNotRetryable(Exception):
    """The task has no safely recoverable failed stage."""


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def source_snapshot_sha256(value):
    """Fingerprint a persisted JSON snapshot independently of object key order."""
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _valid_digest(value):
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _valid_recovery_task_id(value):
    return isinstance(value, str) and re.fullmatch(r"TASK-[a-f0-9]{12}", value) is not None


def _review_terms(value, *, maximum, max_length):
    return (isinstance(value, list) and 1 <= len(value) <= maximum
            and all(isinstance(term, str) and term == term.strip()
                    and 3 <= len(term) <= max_length and all(" " <= char <= "~" for char in term)
                    and re.search(r"[A-Za-z]{3}", term) and not term.lower().startswith("patsnap:")
                    for term in value)
            and len({_query_key(term) for term in value}) == len(value))


def _has_reviewed_anchor(query, anchors):
    query_key = _query_key(query)
    return any(re.search(r"(?<![a-z])" + re.escape(_query_key(anchor)) + r"(?![a-z])", query_key)
               for anchor in anchors)


def _validate_source_review(review):
    fields = {"version", "task_id", "plan_sha256", "checkpoint", "anchors", "queries", "reason"}
    if not isinstance(review, dict) or review.keys() != fields:
        raise ValueError("来源补检审阅文件字段无效")
    if type(review["version"]) is not int or review["version"] != 1:
        raise ValueError("来源补检审阅版本无效")
    if not _valid_recovery_task_id(review["task_id"]):
        raise ValueError("来源补检任务编号无效")
    checkpoint = review["checkpoint"]
    if (not isinstance(checkpoint, dict)
            or checkpoint.keys() != {"job_id", "job_key", "payload_sha256", "result_sha256"}
            or checkpoint["job_key"] != _FIRST_SOURCE_RECOVERY_KEY):
        raise ValueError("来源补检审阅必须绑定第一轮补检检查点")
    if not isinstance(checkpoint["job_id"], str):
        raise ValueError("来源补检检查点编号无效")
    try:
        canonical_job_id = str(uuid.UUID(checkpoint["job_id"]))
    except ValueError:
        raise ValueError("来源补检检查点编号无效") from None
    if (checkpoint["job_id"] != canonical_job_id or not _valid_digest(review["plan_sha256"])
            or not _valid_digest(checkpoint["payload_sha256"])
            or not _valid_digest(checkpoint["result_sha256"])):
        raise ValueError("来源补检检查点编号或指纹无效")
    reason = review["reason"]
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 300 or not reason.isprintable():
        raise ValueError("来源补检审阅原因无效")
    if not _review_terms(review["anchors"], maximum=2, max_length=100) or any(
        re.search(r"\b(?:AND|OR|NOT)\b|[\"()\[\]:]", anchor, re.I) for anchor in review["anchors"]
    ):
        raise ValueError("来源补检主题锚无效")
    if not _review_terms(review["queries"], maximum=2, max_length=240) or not all(
        _has_reviewed_anchor(query, review["anchors"]) for query in review["queries"]
    ):
        raise ValueError("补检查询须为一至两条包含审阅主题锚的英文检索式")


def _query_history(search, *, required=True):
    if search is None and not required:
        return []
    queries = search.get("queries") if isinstance(search, dict) else None
    if not isinstance(queries, list) or any(not isinstance(query, str) for query in queries):
        raise TaskNotRetryable("检查点缺少真实检索记录")
    history = [query for query in queries if _query_key(query) not in {"", "previous"}]
    if required and not history:
        raise TaskNotRetryable("检查点缺少真实检索记录")
    return history


def _executed_supplement_queries(payload, result, *, required=True):
    prior = {_query_key(query) for query in _query_history(payload.get("search"))}
    return [
        query for query in _query_history(result.get("retrieval"), required=required)
        if _query_key(query) not in prior
    ]


def _distinct_query_history(*histories):
    by_key = {}
    for history in histories:
        for query in history:
            by_key.setdefault(_query_key(query), query)
    return list(by_key.values())


def _reviewed_search_history(retrieval, original_payload, original_data, payload, data, anchors):
    initial = _query_history(retrieval)
    first_extra = _executed_supplement_queries(original_payload, original_data, required=False)
    recovery_extra = _executed_supplement_queries(payload, data)
    if not any(not _has_reviewed_anchor(query, anchors) for query in recovery_extra
               if not _query_key(query).startswith("patsnap:")):
        raise TaskNotRetryable("检查点未记录第一轮旧检索器缺少主题锚的公开补检")
    confirmed = {_query_key(query) for query in initial + first_extra + recovery_extra}
    observed = _distinct_query_history(
        initial, _query_history(original_payload["search"]),
        _query_history(original_data.get("retrieval"), required=False),
        _query_history(payload["search"]), _query_history(data["retrieval"]),
    )
    return observed, [query for query in observed if _query_key(query) not in confirmed]


def _source_recovery_payload(job_id, payload, data):
    recovery_round = payload.get("source_recovery_round", 0)
    if recovery_round != 0:
        raise TaskNotRetryable("该任务已使用一次来源补检恢复")
    sources = data.get("sources")
    if not isinstance(sources, list):
        raise TaskNotRetryable("来源筛选检查点缺少候选来源")

    search = dict(payload.get("search") or {})
    queries = list(search.get("queries") or [])
    retrieval = data.get("retrieval")
    if isinstance(retrieval, dict) and isinstance(retrieval.get("queries"), list):
        # Legacy results used "previous" as a merge label for the initial queries.
        queries.extend(query for query in retrieval["queries"] if query != "previous")
        search.update(retrieval)
    else:
        alternate = plan_search_queries(payload["plan"], payload["topic"], supplement=True, limit=3)
        queries.extend([query for query in alternate if query not in queries][:2])
    search["queries"] = list(dict.fromkeys(queries))

    return {**payload, "mode": "screen", "sources": sources, "prior_screening": data["screening"],
            "source_recovery_round": recovery_round + 1, "source_checkpoint_job_id": str(job_id),
            "search": search}


class PostgresTaskQueue:
    def __init__(self, connection, *, owner_unlimited_fast_user_ids=()):
        self.connection = connection
        self.owner_unlimited_fast_user_ids = frozenset(
            str(user_id) for user_id in owner_unlimited_fast_user_ids
        )

    def create_task(self, *, user_id, topic, tier, confirmed_intent=None):
        topic = str(topic or "").strip()
        tier = str(tier or "").strip()
        if not 2 <= len(topic) <= 500 or tier not in VALID_TIERS:
            raise ValueError("任务主题或版本无效")
        if confirmed_intent is not None:
            confirmed_intent = validate_intent(confirmed_intent)
            if confirmed_intent["tier"] != tier:
                raise ValueError("题目结果与任务版本不一致")
        task_id = "TASK-" + uuid.uuid4().hex[:12]
        job_id = str(uuid.uuid4())
        cursor = self.connection.cursor()
        owner_fast_access = tier == "fast" and str(user_id) in self.owner_unlimited_fast_user_ids
        try:
            if not owner_fast_access:
                # Self-heal a missing row only for accounts with no task history.
                # ON CONFLICT deliberately leaves reserved/consumed state intact.
                cursor.execute(
                    """INSERT INTO free_entitlements(user_id,state,updated_at)
                         SELECT %s,'available',CURRENT_TIMESTAMP
                          WHERE NOT EXISTS (
                              SELECT 1 FROM research_tasks WHERE user_id=%s
                          )
                         ON CONFLICT(user_id) DO NOTHING""",
                    (str(user_id), str(user_id)),
                )
                cursor.execute(
                    """SELECT state FROM free_entitlements WHERE user_id=%s FOR UPDATE""",
                    (str(user_id),),
                )
                row = cursor.fetchone()
                if not row or row[0] != "available":
                    raise FreeEntitlementUnavailable("当前账户没有可用的首次免费资格")
            cursor.execute(
                """INSERT INTO research_tasks
                       (task_id,user_id,topic,tier,status,current_stage,expires_at)
                     VALUES (%s,%s,%s,%s,'queued','P1',CURRENT_TIMESTAMP + INTERVAL '7 days')""",
                (task_id, str(user_id), topic, tier),
            )
            if not owner_fast_access:
                cursor.execute(
                    """UPDATE free_entitlements SET state='reserved',task_id=%s,updated_at=CURRENT_TIMESTAMP
                         WHERE user_id=%s AND state='available'""",
                    (task_id, str(user_id)),
                )
            if confirmed_intent is None:
                cursor.execute(
                    """INSERT INTO research_task_jobs
                           (job_id,task_id,job_key,stage,status,payload)
                         VALUES (%s,%s,'P1','P1','pending',%s::jsonb)""",
                    (job_id, task_id, _json({"topic": topic, "tier": tier})),
                )
            else:
                cursor.execute(
                    """INSERT INTO research_task_jobs
                           (job_id,task_id,job_key,stage,status,payload,result)
                         VALUES (%s,%s,'P1','P1','succeeded',%s::jsonb,%s::jsonb)""",
                    (job_id, task_id, _json({"topic": topic, "tier": tier}),
                     _json({"data": confirmed_intent, "usage": {"prompt_tokens": 0,
                            "completion_tokens": 0, "total_tokens": 0, "attempts": 0}})),
                )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        return {"task_id": task_id, "topic": topic, "tier": tier,
                "status": "queued", "current_stage": "P1"}

    def task_progress(self, *, user_id, task_id):
        cursor = self.connection.cursor()
        cursor.execute(
            """SELECT t.task_id,t.topic,t.tier,t.status,t.current_stage,t.created_at,t.updated_at,
                      j.result
                 FROM research_tasks t
                 LEFT JOIN LATERAL (
                     SELECT result FROM research_task_jobs
                      WHERE task_id=t.task_id AND status='succeeded'
                      ORDER BY updated_at DESC LIMIT 1
                 ) j ON TRUE
                WHERE t.task_id=%s AND t.user_id=%s""",
            (str(task_id), str(user_id)),
        )
        row = cursor.fetchone()
        if not row:
            raise LookupError("任务不存在")
        result = dict(zip(("task_id", "topic", "tier", "status", "current_stage",
                           "created_at", "updated_at", "stage_result"), row))
        for name in ("created_at", "updated_at"):
            if hasattr(result[name], "isoformat"):
                result[name] = result[name].isoformat()
        return result

    def recent_tasks(self, *, user_id, limit=10):
        """Return minimal summaries for the signed-in user's recent tasks."""
        try:
            limit = max(1, min(20, int(limit)))
        except (TypeError, ValueError):
            limit = 10
        cursor = self.connection.cursor()
        cursor.execute(
            """SELECT task_id,topic,tier,status,current_stage,created_at,updated_at
                 FROM research_tasks
                WHERE user_id=%s
                ORDER BY CASE WHEN status IN ('queued','running') THEN 0 ELSE 1 END,
                         updated_at DESC
                LIMIT %s""",
            (str(user_id), limit),
        )
        tasks = []
        for row in cursor.fetchall():
            task = dict(zip(("task_id", "topic", "tier", "status", "current_stage",
                             "created_at", "updated_at"), row))
            for name in ("created_at", "updated_at"):
                if hasattr(task[name], "isoformat"):
                    task[name] = task[name].isoformat()
            tasks.append(task)
        return tasks

    def retry_failed_task(self, *, user_id, task_id):
        """Requeue only this owner's failed current stage, preserving prior checkpoints."""
        cursor = self.connection.cursor()
        try:
            cursor.execute(
                """SELECT status,current_stage,tier FROM research_tasks
                     WHERE task_id=%s AND user_id=%s FOR UPDATE""",
                (str(task_id), str(user_id)),
            )
            task = cursor.fetchone()
            if not task:
                raise LookupError("任务不存在")
            if task[0] != "failed":
                raise TaskNotRetryable("任务当前不是失败状态")
            stage = str(task[1] or "").upper()
            if stage not in VALID_STAGES:
                raise TaskNotRetryable("任务没有可恢复的失败阶段")

            cursor.execute(
                """SELECT job_id,status,payload,result FROM research_task_jobs
                     WHERE task_id=%s AND stage=%s AND (
                         status='permanent_failed' OR (
                             status='succeeded' AND transition_status='done'
                             AND transition_error IS NOT NULL
                         )
                     )
                     ORDER BY updated_at DESC LIMIT 1 FOR UPDATE""",
                (str(task_id), stage),
            )
            job = cursor.fetchone()
            if not job:
                raise TaskNotRetryable("该阶段没有可安全重试的失败作业")

            job_id, status, payload, result = job
            recovery = None
            if status == "succeeded" and stage == "P3":
                data = (result or {}).get("data") or {}
                screening = data.get("screening") or {}
                if (screening.get("quality_gate") or {}).get("passed") is False:
                    recovery = _source_recovery_payload(job_id, payload, data)

            entitlement = self._retry_entitlement_mode(cursor, user_id, task_id, task[2], lock=True)
            if entitlement == "reserve_available":
                self._reserve_retry_entitlement(cursor, user_id, task_id)

            if recovery is not None:
                job_key = "P3:screen:supplement:%d" % recovery["source_recovery_round"]
                if not self._enqueue(cursor, task_id=task_id, job_key=job_key, stage=stage, payload=recovery):
                    raise TaskNotRetryable("该任务已创建来源补检恢复作业")
            elif status == "succeeded":
                cursor.execute(
                    """UPDATE research_task_jobs
                          SET transition_status='pending',transition_attempts=0,transition_error=NULL,
                              available_at=CURRENT_TIMESTAMP,lease_token=NULL,lease_until=NULL,
                              updated_at=CURRENT_TIMESTAMP
                        WHERE job_id=%s AND status='succeeded' AND transition_status='done'
                          AND transition_error IS NOT NULL""",
                    (str(job_id),),
                )
            else:
                cursor.execute(
                    """UPDATE research_task_jobs
                          SET status='pending',attempt=0,result=NULL,error_code=NULL,
                              available_at=CURRENT_TIMESTAMP,lease_token=NULL,lease_until=NULL,
                              transition_status='not_ready',transition_attempts=0,
                              transition_error=NULL,updated_at=CURRENT_TIMESTAMP
                        WHERE job_id=%s AND status='permanent_failed'""",
                    (str(job_id),),
                )
            cursor.execute(
                """UPDATE research_tasks SET status='queued',updated_at=CURRENT_TIMESTAMP
                     WHERE task_id=%s AND user_id=%s AND status='failed'""",
                (str(task_id), str(user_id)),
            )
            self.connection.commit()
            return {"task_id": str(task_id), "status": "queued", "current_stage": stage}
        except Exception:
            self.connection.rollback()
            raise

    def _retry_entitlement_mode(self, cursor, user_id, task_id, tier, *, lock):
        if tier == "fast" and str(user_id) in self.owner_unlimited_fast_user_ids:
            return "owner_unlimited_fast"
        sql = "SELECT state,task_id FROM free_entitlements WHERE user_id=%s"
        cursor.execute(sql + (" FOR UPDATE" if lock else ""), (str(user_id),))
        entitlement = cursor.fetchone()
        if not entitlement:
            return "no_entitlement_record"
        state, reserved_task = entitlement
        if state == "available" and not reserved_task:
            return "reserve_available"
        if state == "reserved" and str(reserved_task) == str(task_id):
            return "existing_reservation"
        raise FreeEntitlementUnavailable("账号的首次免费资格当前不可用于恢复此任务")

    @staticmethod
    def _reserve_retry_entitlement(cursor, user_id, task_id):
        cursor.execute(
            """UPDATE free_entitlements SET state='reserved',task_id=%s,
                      updated_at=CURRENT_TIMESTAMP
                 WHERE user_id=%s AND state='available' AND task_id IS NULL""",
            (str(task_id), str(user_id)),
        )

    def inspect_source_checkpoint(self, task_id):
        """Read the fingerprints and query history needed to prepare a source review."""
        if not _valid_recovery_task_id(task_id):
            raise ValueError("来源补检任务编号无效")
        cursor = self.connection.cursor()
        try:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY", ())
            cursor.execute(
                "SELECT user_id,topic,tier,status,current_stage FROM research_tasks WHERE task_id=%s",
                (task_id,),
            )
            task = cursor.fetchone()
            if not task:
                raise LookupError("任务不存在")
            user_id, topic, tier, status, stage = task
            jobs = self._source_review_jobs(cursor, task_id)
            checkpoint = None
            observed = []
            for job_id, key, job_status, payload, result, transition_status, error in reversed(jobs.values()):
                data = result.get("data", {}) if isinstance(result, dict) else {}
                if key == "P3:retrieve" and data:
                    observed.append(_query_history(data, required=False))
                elif key.startswith("P3:screen"):
                    observed.extend((
                        _query_history(payload.get("search"), required=False),
                        _query_history(data.get("retrieval"), required=False),
                    ))
                    quality = (data.get("screening") or {}).get("quality_gate") or {}
                    if (job_status == "succeeded" and transition_status == "done" and error
                            and quality.get("passed") is False):
                        checkpoint = {
                            "job_id": str(job_id), "job_key": key,
                            "payload_sha256": source_snapshot_sha256(payload),
                            "result_sha256": source_snapshot_sha256(result),
                        }
            plan = jobs.get("P2")
            plan_data = plan[4].get("data") if plan and plan[2] == "succeeded" and isinstance(plan[4], dict) else None
            return {
                "task_id": task_id, "owner_user_id": str(user_id), "topic": topic, "tier": tier,
                "status": status, "current_stage": stage,
                "plan_sha256": source_snapshot_sha256(plan_data) if isinstance(plan_data, dict) else None,
                "checkpoint": checkpoint, "previous_queries": _distinct_query_history(*observed),
                "existing_recovery_job_key": _REVIEWED_SOURCE_RECOVERY_KEY if _REVIEWED_SOURCE_RECOVERY_KEY in jobs else None,
            }
        finally:
            self.connection.rollback()

    def reviewed_source_recovery(self, review, *, apply=False, expected_preview_sha256=None):
        """Preview or enqueue one operator-reviewed correction of a legacy P3 retry."""
        _validate_source_review(review)
        if (apply and not _valid_digest(expected_preview_sha256)
                or not apply and expected_preview_sha256 is not None):
            raise ValueError("只有应用补检修复时才必须提供预检指纹")
        review_sha256 = source_snapshot_sha256(review)
        task_id = review["task_id"]
        cursor = self.connection.cursor()
        try:
            if not apply:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY", ())
            sql = "SELECT user_id,topic,tier,status,current_stage FROM research_tasks WHERE task_id=%s"
            cursor.execute(sql + (" FOR UPDATE" if apply else ""), (task_id,))
            task = cursor.fetchone()
            if not task:
                raise LookupError("任务不存在")
            user_id, topic, tier, status, stage = task
            if self.owner_unlimited_fast_user_ids and (
                tier != "fast" or str(user_id) not in self.owner_unlimited_fast_user_ids
            ):
                raise FreeEntitlementUnavailable("提供的主理人资格与此快速版任务所有者不符")

            existing = self._reviewed_source_job(cursor, task_id)
            if existing:
                job_id, job_status, payload = existing
                saved = payload.get("source_query_review") if isinstance(payload, dict) else None
                if not isinstance(saved, dict):
                    raise TaskNotRetryable("该任务已存在不同的审阅补检作业")
                preview_sha256 = saved.get("preview_sha256")
                if (saved.get("review_sha256") != review_sha256 or not _valid_digest(preview_sha256)
                        or apply and preview_sha256 != expected_preview_sha256):
                    raise TaskNotRetryable("该任务已存在不同的审阅补检作业")
                self.connection.rollback()
                return {"task_id": task_id, "job_id": str(job_id), "job_key": _REVIEWED_SOURCE_RECOVERY_KEY,
                        "status": "already_enqueued", "job_status": job_status,
                        "preview_sha256": preview_sha256}
            if (status, stage) != ("failed", "P3"):
                raise TaskNotRetryable("任务当前不是来源筛选失败状态")
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM research_task_jobs WHERE task_id=%s AND stage='P4')",
                (task_id,),
            )
            if cursor.fetchone()[0]:
                raise TaskNotRetryable("任务已进入 P4，不能修复旧来源补检")

            payload, data, previous_queries, uncertain = self._reviewed_source_checkpoint(cursor, review, topic, tier)
            prior_keys = {_query_key(query) for query in previous_queries}
            if any(_query_key(query) in prior_keys for query in review["queries"]):
                raise TaskNotRetryable("审阅查询已执行，请重新审阅未执行查询")
            entitlement = self._retry_entitlement_mode(cursor, user_id, task_id, tier, lock=apply)
            if entitlement == "no_entitlement_record":
                raise FreeEntitlementUnavailable("缺少首次免费资格，无法应用来源补检修复")
            preview = {
                "task_id": task_id, "job_key": _REVIEWED_SOURCE_RECOVERY_KEY,
                "checkpoint_job_id": review["checkpoint"]["job_id"],
                "review_sha256": review_sha256, "entitlement_mode": entitlement,
                "previous_queries": previous_queries, "queries": review["queries"],
                "uncertain_queries": uncertain,
            }
            preview_sha256 = source_snapshot_sha256(preview)
            if not apply:
                self.connection.rollback()
                return {**preview, "status": "ready", "preview_sha256": preview_sha256}
            if preview_sha256 != expected_preview_sha256:
                raise TaskNotRetryable("预检已变化，请重新核对")

            search = {
                **payload["search"], **data["retrieval"],
                "queries": previous_queries, "uncertain_queries": uncertain,
            }
            recovery = {
                **payload, "mode": "screen", "sources": data["sources"], "prior_screening": data["screening"],
                "source_recovery_round": 2, "source_checkpoint_job_id": review["checkpoint"]["job_id"],
                "search": search, "source_query_review": {
                    **review, "review_sha256": review_sha256, "preview_sha256": preview_sha256,
                    "entitlement_mode": entitlement,
                },
            }
            if entitlement == "reserve_available":
                self._reserve_retry_entitlement(cursor, user_id, task_id)
            if not self._enqueue(cursor, task_id=task_id, job_key=_REVIEWED_SOURCE_RECOVERY_KEY,
                                 stage="P3", payload=recovery):
                raise TaskNotRetryable("该任务已存在来源补检修复作业")
            cursor.execute(
                """UPDATE research_tasks SET status='queued',updated_at=CURRENT_TIMESTAMP
                     WHERE task_id=%s AND user_id=%s AND status='failed' AND current_stage='P3'
                     RETURNING task_id""",
                (task_id, str(user_id)),
            )
            if not cursor.fetchone():
                raise TaskNotRetryable("任务状态已变化")
            job_id, _, _ = self._reviewed_source_job(cursor, task_id)
            self.connection.commit()
            return {**preview, "job_id": str(job_id), "status": "queued", "preview_sha256": preview_sha256}
        except Exception:
            self.connection.rollback()
            raise

    @staticmethod
    def _reviewed_source_job(cursor, task_id):
        cursor.execute(
            "SELECT job_id,status,payload FROM research_task_jobs WHERE task_id=%s AND job_key=%s",
            (task_id, _REVIEWED_SOURCE_RECOVERY_KEY),
        )
        return cursor.fetchone()

    @staticmethod
    def _source_review_jobs(cursor, task_id):
        cursor.execute(
            """SELECT job_id,job_key,status,payload,result,transition_status,transition_error
                 FROM research_task_jobs WHERE task_id=%s AND (
                     job_key IN ('P2','P3:retrieve','P3:screen')
                     OR (stage='P3' AND job_key LIKE %s)
                 )
                 ORDER BY created_at DESC,job_key DESC""",
            (task_id, "P3:screen:supplement:%"),
        )
        return {row[1]: row for row in cursor.fetchall()}

    def _reviewed_source_checkpoint(self, cursor, review, topic, tier):
        jobs = self._source_review_jobs(cursor, review["task_id"])
        latest = next((row for key, row in jobs.items() if key.startswith("P3:screen")), None)
        checkpoint = review["checkpoint"]
        if not latest or latest[1] != checkpoint["job_key"] or str(latest[0]) != checkpoint["job_id"]:
            raise TaskNotRetryable("最新来源筛选检查点与审阅文件不符")
        _, _, status, payload, result, transition_status, transition_error = latest
        if (status != "succeeded" or transition_status != "done" or not transition_error
                or not isinstance(payload, dict)
                or type(payload.get("source_recovery_round")) is not int or payload["source_recovery_round"] != 1
                or payload.get("source_query_review") is not None):
            raise TaskNotRetryable("只有第一轮旧来源补检的质量失败可以审阅修复")
        if (source_snapshot_sha256(payload) != checkpoint["payload_sha256"]
                or source_snapshot_sha256(result) != checkpoint["result_sha256"]):
            raise TaskNotRetryable("来源筛选作业已变化，请重新审阅")

        plan = jobs.get("P2")
        retrieval = jobs.get("P3:retrieve")
        original = jobs.get("P3:screen")
        if (not all(row and row[2] == "succeeded" and isinstance(row[3], dict) and isinstance(row[4], dict)
                    and isinstance(row[4].get("data"), dict) for row in (plan, retrieval, original))
                or payload.get("source_checkpoint_job_id") != str(original[0])):
            raise TaskNotRetryable("任务缺少可核验的 P2 或初次 P3 检查点")
        if (source_snapshot_sha256(plan[4]["data"]) != review["plan_sha256"]
                or payload.get("plan") != plan[4]["data"] or payload.get("topic") != topic
                or payload.get("tier") != tier):
            raise TaskNotRetryable("任务范围或 P2 计划快照与审阅文件不符")
        data = result.get("data") if isinstance(result, dict) else None
        screening = data.get("screening") if isinstance(data, dict) else None
        quality = screening.get("quality_gate") if isinstance(screening, dict) else None
        if (not isinstance(quality, dict) or quality.get("passed") is not False
                or not isinstance(data.get("sources"), list)):
            raise TaskNotRetryable("检查点缺少明确失败的来源质量结果或候选来源")
        history, uncertain = _reviewed_search_history(
            retrieval[4]["data"], original[3], original[4]["data"], payload, data, review["anchors"],
        )
        return payload, data, history, uncertain

    def task_delivery(self, *, user_id, task_id):
        cursor = self.connection.cursor()
        cursor.execute(
            """SELECT t.topic,t.tier,j.result
                 FROM research_tasks t JOIN research_task_jobs j ON j.task_id=t.task_id
                WHERE t.task_id=%s AND t.user_id=%s AND t.status IN ('completed','partial')
                  AND j.job_key='P9' AND j.status='succeeded'""",
            (str(task_id), str(user_id)),
        )
        row = cursor.fetchone()
        if not row or not isinstance(row[2], dict) or not isinstance(row[2].get("data"), dict):
            raise LookupError("交付物不存在")
        cursor.execute(
            """SELECT artifact_id,kind,content_type,expires_at
                 FROM task_artifacts WHERE task_id=%s AND status='published' AND downloadable=TRUE
                 ORDER BY kind""", (str(task_id),),
        )
        artifacts = []
        for artifact_id, kind, content_type, expires_at in cursor.fetchall():
            artifacts.append({"artifact_id": str(artifact_id), "kind": kind,
                              "content_type": content_type,
                              "expires_at": expires_at.isoformat() if hasattr(expires_at, "isoformat") else expires_at})
        if len({item["kind"] for item in artifacts}) < 3:
            raise RuntimeError("交付文件尚未全部发布")
        return {"task_id": str(task_id), "topic": row[0], "tier": row[1],
                "final_delivery": row[2]["data"], "artifacts": artifacts}

    def continue_after_intent(self, *, user_id, task_id, clarification):
        clarification = str(clarification or "").strip()
        cursor = self.connection.cursor()
        try:
            cursor.execute(
                """SELECT t.topic,t.tier,t.status,j.result
                     FROM research_tasks t JOIN research_task_jobs j ON j.task_id=t.task_id
                    WHERE t.task_id=%s AND t.user_id=%s AND j.job_key='P1'
                      AND j.status='succeeded' FOR UPDATE OF t""",
                (str(task_id), str(user_id)),
            )
            row = cursor.fetchone()
            if not row or row[2] not in ("queued", "running"):
                raise LookupError("任务不存在或当前不能继续")
            intent = (row[3] or {}).get("data")
            if not isinstance(intent, dict):
                raise RuntimeError("P1 结果尚未就绪")
            if intent.get("need_clarification") and not clarification:
                raise ValueError("该任务需要先确认研究方向")
            created = self._enqueue(
                cursor, task_id=str(task_id), job_key="P2", stage="P2",
                payload={"topic": row[0], "tier": row[1], "intent": intent,
                         "clarification": clarification},
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        return {"task_id": str(task_id), "status": "queued", "current_stage": "P2",
                "accepted": created}

    def enqueue(self, *, task_id, job_key, stage, payload):
        cursor = self.connection.cursor()
        try:
            created = self._enqueue(cursor, task_id=task_id, job_key=job_key,
                                    stage=stage, payload=payload)
            self.connection.commit()
            return created
        except Exception:
            self.connection.rollback()
            raise

    def _enqueue(self, cursor, *, task_id, job_key, stage, payload):
        stage = str(stage).upper()
        if stage not in VALID_STAGES or not isinstance(payload, dict):
            raise ValueError("阶段作业无效")
        cursor.execute(
            """INSERT INTO research_task_jobs
                   (job_id,task_id,job_key,stage,status,payload)
                 VALUES (%s,%s,%s,%s,'pending',%s::jsonb)
                 ON CONFLICT (task_id,job_key) DO NOTHING RETURNING job_id""",
            (str(uuid.uuid4()), str(task_id), str(job_key), stage, _json(payload)),
        )
        created = bool(cursor.fetchone())
        if created:
            cursor.execute(
                """UPDATE research_tasks SET status='queued',current_stage=%s,updated_at=CURRENT_TIMESTAMP
                     WHERE task_id=%s AND status IN ('queued','running')""", (stage, str(task_id)),
            )
        return created

    def stage_jobs(self, *, task_id, stage):
        cursor = self.connection.cursor()
        cursor.execute(
            """SELECT job_key,status,payload,result FROM research_task_jobs
                 WHERE task_id=%s AND stage=%s ORDER BY created_at,job_key""",
            (str(task_id), str(stage).upper()),
        )
        return [{"job_key": row[0], "status": row[1], "payload": row[2], "result": row[3]}
                for row in cursor.fetchall()]

    def complete_task(self, task_id):
        cursor = self.connection.cursor()
        try:
            cursor.execute(
                """UPDATE research_tasks SET status='completed',current_stage='P9',updated_at=CURRENT_TIMESTAMP
                     WHERE task_id=%s AND status IN ('queued','running') RETURNING user_id""",
                (str(task_id),),
            )
            row = cursor.fetchone()
            if not row:
                self.connection.rollback()
                return False
            cursor.execute(
                """UPDATE free_entitlements SET state='consumed',task_id=NULL,updated_at=CURRENT_TIMESTAMP
                     WHERE user_id=%s AND task_id=%s AND state='reserved'""",
                (str(row[0]), str(task_id)),
            )
            self.connection.commit()
            return True
        except Exception:
            self.connection.rollback()
            raise

    def claim_next(self, *, lease_seconds=900):
        lease_seconds = int(lease_seconds)
        if not 30 <= lease_seconds <= 3600:
            raise ValueError("任务租约必须在 30-3600 秒之间")
        token = str(uuid.uuid4())
        cursor = self.connection.cursor()
        cursor.execute(
            """WITH candidate AS (
                   SELECT job_id FROM research_task_jobs
                    -- A timed-out SCF invocation leaves its job in `running`.
                    -- Once its lease expires, let the next timer invocation reclaim
                    -- it (with a new fencing token) instead of stranding the task.
                    WHERE status IN ('pending','retryable_failed','running') AND attempt<3
                      AND available_at<=CURRENT_TIMESTAMP
                      AND (lease_until IS NULL OR lease_until<CURRENT_TIMESTAMP)
                    ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1
               )
               UPDATE research_task_jobs j
                  SET status='running',attempt=attempt+1,lease_token=%s,
                      lease_until=CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'),
                      updated_at=CURRENT_TIMESTAMP
                 FROM candidate WHERE j.job_id=candidate.job_id
               RETURNING j.job_id,j.task_id,j.job_key,j.stage,j.attempt,j.payload""",
            (token, lease_seconds),
        )
        row = cursor.fetchone()
        if not row:
            self.connection.commit()
            return None
        cursor.execute(
            """UPDATE research_tasks SET status='running',current_stage=%s,updated_at=CURRENT_TIMESTAMP
                 WHERE task_id=%s AND status='queued'""",
            (row[3], row[1]),
        )
        self.connection.commit()
        return {"job_id": str(row[0]), "task_id": row[1], "job_key": row[2],
                "stage": row[3], "attempt": row[4], "payload": row[5], "lease_token": token}

    def claim_transition(self, *, lease_seconds=120):
        lease_seconds = int(lease_seconds)
        if not 30 <= lease_seconds <= 900:
            raise ValueError("阶段推进租约必须在 30-900 秒之间")
        token = str(uuid.uuid4())
        cursor = self.connection.cursor()
        cursor.execute(
            """WITH candidate AS (
                   SELECT job_id FROM research_task_jobs
                    WHERE status='succeeded' AND transition_status IN ('pending','running')
                      AND transition_attempts<3 AND available_at<=CURRENT_TIMESTAMP
                      AND (lease_until IS NULL OR lease_until<CURRENT_TIMESTAMP)
                    ORDER BY updated_at FOR UPDATE SKIP LOCKED LIMIT 1
               )
               UPDATE research_task_jobs j
                  SET transition_status='running',transition_attempts=transition_attempts+1,
                      lease_token=%s,lease_until=CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'),
                      updated_at=CURRENT_TIMESTAMP
                 FROM candidate WHERE j.job_id=candidate.job_id
               RETURNING j.job_id,j.task_id,j.job_key,j.stage,j.attempt,j.payload,j.result,j.transition_attempts""",
            (token, lease_seconds),
        )
        row = cursor.fetchone()
        self.connection.commit()
        if not row:
            return None
        return {"job_id": str(row[0]), "task_id": row[1], "job_key": row[2],
                "stage": row[3], "attempt": row[4], "payload": row[5], "result": row[6],
                "transition_attempt": row[7], "lease_token": token}

    def finish_transition(self, job, *, error_code=None):
        failed = error_code is not None
        attempts = int(job.get("transition_attempt", 1))
        retrying = failed and attempts < 3
        cursor = self.connection.cursor()
        cursor.execute(
            """UPDATE research_task_jobs
                  SET transition_status=%s,transition_error=%s,
                      available_at=CASE WHEN %s THEN CURRENT_TIMESTAMP + INTERVAL '60 seconds'
                                        ELSE available_at END,
                      lease_token=NULL,lease_until=NULL,updated_at=CURRENT_TIMESTAMP
                WHERE job_id=%s AND status='succeeded' AND transition_status='running'
                  AND lease_token=%s AND lease_until>=CURRENT_TIMESTAMP RETURNING task_id""",
            ("pending" if retrying else "done", error_code, retrying,
             str(job["job_id"]), str(job["lease_token"])),
        )
        row = cursor.fetchone()
        if not row:
            self.connection.rollback()
            return False
        if failed and not retrying:
            cursor.execute(
                """UPDATE research_tasks SET status='failed',updated_at=CURRENT_TIMESTAMP
                     WHERE task_id=%s AND status IN ('queued','running')""", (row[0],),
            )
            cursor.execute(
                """UPDATE free_entitlements SET state='available',task_id=NULL,updated_at=CURRENT_TIMESTAMP
                     WHERE task_id=%s AND state='reserved'""", (row[0],),
            )
        self.connection.commit()
        return True

    def finish(self, job, *, result=None, error_code=None, retry_delay_seconds=None):
        token = str(job["lease_token"])
        cursor = self.connection.cursor()
        if error_code is None:
            status = "succeeded"
            available_at_sql = "available_at"
        elif retry_delay_seconds is not None:
            status = "retryable_failed"
            available_at_sql = "CURRENT_TIMESTAMP + (%s * INTERVAL '1 second')"
        else:
            status = "permanent_failed"
            available_at_sql = "available_at"
        params = [status, _json(result) if result is not None else None, error_code, status]
        if retry_delay_seconds is not None:
            params.append(max(1, int(retry_delay_seconds)))
        params.extend((str(job["job_id"]), token))
        cursor.execute(
            """UPDATE research_task_jobs
                  SET status=%s,result=%s::jsonb,error_code=%s,
                      transition_status=CASE WHEN %s='succeeded' THEN 'pending' ELSE 'not_ready' END,
                      available_at=""" + available_at_sql + """,
                      lease_token=NULL,lease_until=NULL,updated_at=CURRENT_TIMESTAMP
                WHERE job_id=%s AND status='running' AND lease_token=%s
                  AND lease_until>=CURRENT_TIMESTAMP RETURNING task_id""",
            tuple(params),
        )
        row = cursor.fetchone()
        if not row:
            self.connection.rollback()
            return False
        if status == "permanent_failed":
            cursor.execute(
                """UPDATE research_tasks SET status='failed',updated_at=CURRENT_TIMESTAMP
                     WHERE task_id=%s AND status='running'""", (row[0],),
            )
            cursor.execute(
                """UPDATE free_entitlements SET state='available',task_id=NULL,updated_at=CURRENT_TIMESTAMP
                     WHERE task_id=%s AND state='reserved'""", (row[0],),
            )
        elif status == "succeeded":
            cursor.execute(
                """UPDATE research_tasks SET updated_at=CURRENT_TIMESTAMP
                     WHERE task_id=%s AND status='running'""", (row[0],),
            )
        self.connection.commit()
        return True


__all__ = ["FreeEntitlementUnavailable", "PostgresTaskQueue"]
