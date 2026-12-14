"""Render and publish the three private artifacts produced by P9."""

from __future__ import annotations

import json
import uuid

from source_catalog import citation_source
from workflow_validation import P9_STORYLINE_OMITTED, REPORT_HAN_MAX, REPORT_HAN_MIN, report_body_han_count


PPT_STORYLINE_DELIVERY_NOTICE = "报告、PPT 逐页内容和参考文献均可下载。PPT 主线仍需核验，暂未交付。"
PPT_STORYLINE_CONTENT_STATUS = {"report": "complete", "ppt_content": "partial", "references": "complete"}


def ppt_storyline_partial_metadata(final_delivery):
    """Recognize only the new, explicitly scoped P9 partial result."""
    if "completion_status" not in final_delivery and "omissions" not in final_delivery:
        return {}
    omissions = final_delivery.get("omissions")
    ppt = final_delivery.get("final_ppt")
    if (final_delivery.get("completion_status") != "partial"
            or not isinstance(omissions, list) or len(omissions) != 1
            or not isinstance(omissions[0], dict)
            or omissions[0].get("scope") != "ppt_storyline"
            or not isinstance(ppt, dict) or ppt.get("storyline") != P9_STORYLINE_OMITTED):
        raise ValueError("P9 部分交付的省略范围无效")
    claim_ids = omissions[0].get("claim_ids")
    if (not isinstance(claim_ids, list) or not claim_ids
            or any(not isinstance(claim_id, str) or not claim_id.strip() for claim_id in claim_ids)
            or len(set(claim_ids)) != len(claim_ids)):
        raise ValueError("P9 部分交付的声明编号无效")
    changes = final_delivery.get("change_log")
    if (not isinstance(changes, list)
            or any(not isinstance(item, dict) or not isinstance(item.get("claim_id"), str) for item in changes)):
        raise ValueError("P9 部分交付缺少有效的变更记录")
    change_ids = {item["claim_id"] for item in changes}
    withheld_ids = {item["claim_id"] for item in changes if item.get("action") == "withheld"}
    if len(change_ids) != len(changes) or withheld_ids != set(claim_ids):
        raise ValueError("P9 部分交付的省略范围与变更记录不一致")
    return {"completion_status": "partial",
            "omissions": [{"scope": "ppt_storyline", "claim_ids": claim_ids}],
            "delivery_notice": PPT_STORYLINE_DELIVERY_NOTICE}


def validate_delivery_report_length(markdown):
    han_count = report_body_han_count(markdown)
    if not REPORT_HAN_MIN <= han_count <= REPORT_HAN_MAX:
        raise ValueError("正式交付报告正文必须为 8000—12000 个汉字；当前 %d 个，未发布交付物" % han_count)


def build_final_artifacts(task_id, final_delivery, stage_payload):
    if not isinstance(final_delivery, dict) or not isinstance(stage_payload, dict):
        raise ValueError("P9 交付输入无效")
    report = final_delivery.get("final_report") or {}
    ppt = final_delivery.get("final_ppt") or {}
    markdown = str(report.get("markdown") or "").strip()
    validate_delivery_report_length(markdown)
    pages = ppt.get("pages")
    sources = stage_payload.get("source_records")
    evidence = stage_payload.get("evidence_records")
    if not markdown or not isinstance(pages, list) or not pages:
        raise ValueError("P9 缺少报告或 PPT 内容")
    if not isinstance(sources, list) or not isinstance(evidence, list):
        raise ValueError("P9 缺少参考文献或证据记录")
    partial = ppt_storyline_partial_metadata(final_delivery)
    if partial:
        markdown = "> 部分交付。 " + partial["delivery_notice"] + "\n\n" + markdown
        sources = [citation_source(source) for source in sources]
    def artifact_id(kind):
        # task_artifacts.artifact_id is a UUID in production. UUID5 keeps each
        # task/kind pair stable across retries without colliding with other kinds.
        return str(uuid.uuid5(uuid.NAMESPACE_URL, "researchdesk:%s:%s" % (task_id, kind)))

    return (
        {"artifact_id": artifact_id("report"), "kind": "report", "extension": "md",
         "content_type": "text/markdown; charset=utf-8", "body": markdown + "\n"},
        {"artifact_id": artifact_id("ppt_content"), "kind": "ppt_content", "extension": "json",
         "content_type": "application/json", "body": json.dumps(
             {"deck_title": ppt.get("deck_title"), "storyline": ppt.get("storyline"), "pages": pages,
              **partial},
             ensure_ascii=False, indent=2)},
        {"artifact_id": artifact_id("references"), "kind": "references", "extension": "json",
         "content_type": "application/json", "body": json.dumps(
             {"sources": sources, "evidence_records": evidence,
              "evidence_version": stage_payload.get("evidence_version", "1.0"), **partial},
             ensure_ascii=False, indent=2)},
    )


def publish_final_artifacts(lifecycle, task_id, final_delivery, stage_payload):
    artifacts = build_final_artifacts(task_id, final_delivery, stage_payload)
    partial = final_delivery.get("completion_status") == "partial"
    publication_options = {"completion_status": "partial"} if partial else {}
    published = [
        lifecycle.publish(task_id=task_id, **publication_options, **artifact)
        for artifact in artifacts
    ]
    if partial and published[-1].get("status") != "published":
        raise RuntimeError("报告、演示内容和参考来源未完成原子发布")
    return published


__all__ = ["build_final_artifacts", "publish_final_artifacts"]
