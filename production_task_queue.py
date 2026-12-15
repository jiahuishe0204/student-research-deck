"""PostgreSQL-backed production task creation and durable job queue."""

from __future__ import annotations

import json
import uuid

from production_artifacts import PPT_STORYLINE_CONTENT_STATUS, ppt_storyline_partial_metadata
from research_sources import plan_search_queries
from workflow_validation import validate_intent


VALID_TIERS = frozenset({"fast", "deep"})
VALID_STAGES = frozenset("P%d" % number for number in range(1, 10))


class FreeEntitlementUnavailable(Exception):
    """The verified user has no available first free delivery entitlement."""


class TaskNotRetryable(Exception):
    """The task has no safely recoverable failed stage."""


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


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

            owner_fast_access = task[2] == "fast" and str(user_id) in self.owner_unlimited_fast_user_ids
            if not owner_fast_access:
                cursor.execute(
                    """SELECT state,task_id FROM free_entitlements WHERE user_id=%s FOR UPDATE""",
                    (str(user_id),),
                )
                entitlement = cursor.fetchone()
                if entitlement:
                    state, reserved_task = entitlement
                    if state == "available" and not reserved_task:
                        cursor.execute(
                            """UPDATE free_entitlements SET state='reserved',task_id=%s,
                                      updated_at=CURRENT_TIMESTAMP
                                 WHERE user_id=%s AND state='available' AND task_id IS NULL""",
                            (str(task_id), str(user_id)),
                        )
                    elif not (state == "reserved" and str(reserved_task) == str(task_id)):
                        raise FreeEntitlementUnavailable("账号的首次免费资格当前不可用于恢复此任务")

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

    def task_delivery(self, *, user_id, task_id):
        cursor = self.connection.cursor()
        cursor.execute(
            """SELECT t.topic,t.tier,j.result,t.status
                 FROM research_tasks t JOIN research_task_jobs j ON j.task_id=t.task_id
                WHERE t.task_id=%s AND t.user_id=%s AND t.status IN ('completed','partial')
                  AND j.job_key='P9' AND j.status='succeeded'""",
            (str(task_id), str(user_id)),
        )
        row = cursor.fetchone()
        if not row or not isinstance(row[2], dict) or not isinstance(row[2].get("data"), dict):
            raise LookupError("交付物不存在")
        final_delivery = row[2]["data"]
        partial = ppt_storyline_partial_metadata(final_delivery)
        if partial and row[3] != partial["completion_status"]:
            raise RuntimeError("任务状态与部分交付结果不一致")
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
        if not PPT_STORYLINE_CONTENT_STATUS.keys() <= {item["kind"] for item in artifacts}:
            raise RuntimeError("交付文件尚未全部发布")
        if partial:
            for item in artifacts:
                if item["kind"] in PPT_STORYLINE_CONTENT_STATUS:
                    item["content_status"] = PPT_STORYLINE_CONTENT_STATUS[item["kind"]]
        return {"task_id": str(task_id), "topic": row[0], "tier": row[1],
                "final_delivery": final_delivery, "artifacts": artifacts, **partial}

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
