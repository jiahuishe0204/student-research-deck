"""Claim and execute one durable production research job."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from p9_reviewed_recovery import (
    assemble_reviewed_p9, load_review, review_audit, verify_reviewed_transition,
)
from production_orchestrator import advance, recover_p9_sources, retrieve_sources
from research_sources import screen_sources_with_quality
from scf_stage_dispatch import dispatch_stage
from source_catalog import citation_source, model_source


def _p9_dispatch_job(queue, job):
    payload = job["payload"]
    recovered = recover_p9_sources(queue, job["task_id"], payload)
    sources = [citation_source(source) for source in (payload.get("source_records") or [])] + recovered
    effective_job = {**job, "payload": {**payload, "source_records": sources}}
    if not recovered:
        return effective_job, None
    snapshot = json.dumps(sources, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return effective_job, hashlib.sha256(snapshot.encode("utf-8")).hexdigest()


def _stage_result(value):
    if isinstance(value, tuple) and len(value) in (2, 3):
        result = {"data": value[0], "usage": value[1]}
        if len(value) == 3:
            result["metadata"] = value[2]
        return result
    return {"data": value, "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                                       "total_tokens": 0, "attempts": 0}}


def _dispatch(workflow, job, root):
    if job["stage"] in ("P6", "P8"):
        payload = job["payload"]
        sources = [model_source(source) for source in payload.get("sources", [])]
        return dispatch_stage(workflow, job["stage"], {**payload, "sources": sources})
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
        prior_screening=payload.get("prior_screening"),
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
            if transition["stage"] == "P9":
                dispatch_transition, source_digest = _p9_dispatch_job(queue, transition)
                if source_digest != transition["result"].get("recovered_p9_source_digest"):
                    raise ValueError("P9 发布时的补充来源与装配快照不一致")
                review = load_review(transition, source_digest)
                verify_reviewed_transition(transition["result"], review)
                transition = dispatch_transition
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
        dispatch_job, source_digest = _p9_dispatch_job(queue, job) if job["stage"] == "P9" else (job, None)
        review = load_review(job, source_digest) if job["stage"] == "P9" else None
        if review is None:
            result = _stage_result(_dispatch(workflow, dispatch_job, Path(root or ".")))
        else:
            output = assemble_reviewed_p9(
                lambda payload: dispatch_stage(workflow, "P9", payload), dispatch_job["payload"], review,
            )
            result = _stage_result(output)
            result["reviewed_p9_recovery"] = review_audit(review)
        if source_digest is not None:
            result["recovered_p9_source_digest"] = source_digest
    except Exception as exc:
        retry_delay = 60 if int(job.get("attempt", 1)) < 3 else None
        queue.finish(job, error_code=type(exc).__name__, retry_delay_seconds=retry_delay)
        raise
    if not queue.finish(job, result=result):
        raise RuntimeError("任务队列租约已失效，拒绝旧 Worker 提交结果")
    return {"accepted": True, "task_id": job["task_id"], "stage": job["stage"],
            "status": "succeeded", "next": "transition_pending", "result": result}


__all__ = ["execute_next_job"]
