"""Claim and execute one durable production research job."""

from __future__ import annotations

from pathlib import Path

from production_orchestrator import advance, retrieve_sources
from research_sources import screen_sources_with_quality
from scf_stage_dispatch import dispatch_stage


def _stage_result(value):
    if isinstance(value, tuple) and len(value) in (2, 3):
        result = {"data": value[0], "usage": value[1]}
        if len(value) == 3:
            result["metadata"] = value[2]
        return result
    return {"data": value, "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                                       "total_tokens": 0, "attempts": 0}}


def _dispatch(workflow, job, root):
    if job["stage"] != "P3":
        return dispatch_stage(workflow, job["stage"], job["payload"])
    payload = job["payload"]
    if payload.get("mode") == "retrieve":
        return retrieve_sources(payload["topic"], payload["plan"], payload["tier"],
                                root=Path(root)), {
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "attempts": 0,
        }
    search = payload.get("search") or {}
    screening, usage, sources, supplement = screen_sources_with_quality(
        workflow, payload["topic"], payload["plan"], payload["sources"], payload["tier"],
        queries=search.get("queries", []),
    )
    data = {"screening": screening, "sources": sources}
    if supplement:
        data["retrieval"] = {"queries": supplement["queries"],
                             "errors": search.get("errors", []) + supplement["errors"]}
    return data, usage


def execute_next_job(queue, workflow, *, root=None, advance_job=advance, publisher_factory=None):
    transition = queue.claim_transition()
    if transition is not None:
        try:
            publisher = publisher_factory() if transition["stage"] == "P9" and publisher_factory else None
            next_stage = advance_job(queue, transition, transition["result"],
                                     root=Path(root or "."), publisher=publisher)
        except Exception as exc:
            # Persist only explicitly allow-listed configuration diagnostics.
            # Provider and database exceptions may contain request details, so
            # keep those limited to their exception class.
            safe_config_prefixes = (
                "生产环境缺少必要变量：", "SCF 临时凭证不完整",
                "EMAIL_FROM 格式无效", "PUBLIC_ORIGIN 必须是",
                "IDENTITY_SECRET 至少需要", "模型预算必须是",
            )
            detail = type(exc).__name__
            if isinstance(exc, RuntimeError):
                message = str(exc)
                if any(message.startswith(prefix) for prefix in safe_config_prefixes):
                    detail += ":" + message[:160]
            queue.finish_transition(transition, error_code=detail)
            raise
        if not queue.finish_transition(transition):
            raise RuntimeError("阶段推进租约已失效，拒绝旧 Worker 提交状态")
        return {"accepted": True, "task_id": transition["task_id"],
                "stage": transition["stage"], "status": "advanced", "next": next_stage}
    job = queue.claim_next()
    if job is None:
        return {"accepted": False, "reason": "empty"}
    try:
        if hasattr(workflow, "set_task_context"):
            workflow.set_task_context(job["task_id"])
        result = _stage_result(_dispatch(workflow, job, Path(root or ".")))
    except Exception as exc:
        retry_delay = 60 if int(job.get("attempt", 1)) < 3 else None
        queue.finish(job, error_code=type(exc).__name__, retry_delay_seconds=retry_delay)
        raise
    if not queue.finish(job, result=result):
        raise RuntimeError("任务队列租约已失效，拒绝旧 Worker 提交结果")
    return {"accepted": True, "task_id": job["task_id"], "stage": job["stage"],
            "status": "succeeded", "next": "transition_pending", "result": result}


__all__ = ["execute_next_job"]
