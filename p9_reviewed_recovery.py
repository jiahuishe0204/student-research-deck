"""Apply a private, snapshot-bound review to one durable P9 job."""

from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re

from report_citations import _source_url
from workflow_validation import P9_STORYLINE_OMITTED, validate_final


_ENV = "P9_REVIEWED_RECOVERY"
_PRIVATE_FILE = Path(__file__).with_name("private_p9_review.json")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_EVIDENCE_MARKER = re.compile(r"\[EV::[^\]\n]+\]")
_REASON = "离线逐处核对报告、要点及讲稿。按现有证据收窄措辞，保留相邻核验结论。"


def snapshot_digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _require(condition):
    if not condition:
        raise ValueError("P9 审核修订与批准快照不一致")


def _unique_json_object(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def has_review_config(task_id):
    configured_task, _, _ = os.environ.get(_ENV, "").partition(":")
    return configured_task == task_id or _PRIVATE_FILE.is_file()


def load_review(job, source_digest):
    """Read the review from private deployment configuration only."""
    configured_task, separator, encoded = os.environ.get(_ENV, "").partition(":")
    try:
        if configured_task:
            _require(not _PRIVATE_FILE.exists())
            if configured_task != job["task_id"]:
                return None
            _require(separator and encoded and len(encoded) <= 16384)
            raw = base64.b64decode(encoded, validate=True)
        else:
            with _PRIVATE_FILE.open("rb") as review_file:
                raw = review_file.read(16385)
            _require(len(raw) <= 16384)
        review = json.loads(raw, object_pairs_hook=_unique_json_object)
    except FileNotFoundError:
        return None
    except (TypeError, ValueError) as exc:
        raise ValueError("P9 审核修订配置无法解析") from exc
    _require(isinstance(review, dict) and isinstance(review.get("task_id"), str))
    if configured_task:
        _require(review["task_id"] == configured_task)
    if review["task_id"] != job["task_id"]:
        return None
    required = {
        "version", "task_id", "payload_sha256", "sources_sha256", "output_sha256",
        "page_id", "claim_ids", "edits",
    }
    _require(isinstance(review, dict) and set(review) == required)
    _require(type(review["version"]) is int and review["version"] == 1)
    for field in ("payload_sha256", "sources_sha256", "output_sha256"):
        _require(isinstance(review[field], str) and _DIGEST.fullmatch(review[field]))
    _require(review["payload_sha256"] == snapshot_digest(job["payload"]))
    _require(review["sources_sha256"] == source_digest)
    return review


def _page(pages, page_id):
    matches = [page for page in pages if page["page_id"] == page_id]
    _require(len(matches) == 1)
    return matches[0]


def _apply_edits(report, page, edits):
    _require(isinstance(edits, list) and 3 <= len(edits) <= 20)
    surfaces = set()
    for edit in edits:
        _require(isinstance(edit, dict) and set(edit) == {"surface", "before", "after"})
        surface, before, after = edit["surface"], edit["before"], edit["after"]
        _require(isinstance(before, str) and before and isinstance(after, str) and before != after)
        _require(_EVIDENCE_MARKER.findall(before) == _EVIDENCE_MARKER.findall(after))
        if surface == "report_markdown":
            target, key = report, surface
        elif surface == "speaker_notes":
            target, key = page, surface
        else:
            target, key = page["on_slide_text"], surface
            _require(type(key) is int and 0 <= key < len(target))
            surface = "on_slide_text"
        text = target[key]
        offset = text.find(before)
        _require(offset >= 0 and offset == text.rfind(before))
        target[key] = text.replace(before, after, 1)
        surfaces.add(surface)
    _require(surfaces == {"report_markdown", "speaker_notes", "on_slide_text"})


def assemble_reviewed_p9(dispatch, payload, review):
    claims = {item["claim_id"]: item for item in payload["claims"]}
    verification = payload["verification"]
    decisions = {item["claim_id"]: item for item in verification["results"]}
    _require(len(claims) == len(payload["claims"]) == len(verification["results"]))
    _require(set(claims) == set(decisions))
    reviewed_ids = review["claim_ids"]
    _require(isinstance(reviewed_ids, list) and 1 <= len(reviewed_ids) <= 4)
    _require(all(isinstance(cid, str) and cid in claims for cid in reviewed_ids))
    handled = set(reviewed_ids)
    _require(len(handled) == len(reviewed_ids))
    page_id = review["page_id"]
    _require(isinstance(page_id, str) and page_id)
    report, ppt = deepcopy(payload["report"]), deepcopy(payload["ppt"])
    page = _page(ppt["pages"], page_id)
    evidence = {item["evidence_id"]: item for item in payload["evidence_records"]}
    sources = {item["source_id"]: item for item in payload["source_records"]}
    for cid in reviewed_ids:
        claim, decision = claims[cid], decisions[cid]
        _require(claim["section_or_page_id"] == page_id and claim["location_type"] == "ppt_slide")
        _require(decision["action"] == "revise" and decision["support_status"] == "partially_supported")
        ids = decision["valid_evidence_ids"]
        _require(ids and set(ids) <= set(evidence) and set(ids) <= set(payload["evidence_ids"]))
        for eid in ids:
            source_id = evidence[eid]["source_id"]
            _require(source_id in sources and _source_url(sources[source_id]))
    _apply_edits(report, page, review["edits"])

    amended = {
        **payload, "report": report, "ppt": ppt,
        "claims": [claim for cid, claim in claims.items() if cid not in handled],
        "verification": {**verification, "results": [item for cid, item in decisions.items() if cid not in handled]},
    }
    output, usage = dispatch(amended)
    log = {item["claim_id"]: item for item in output["change_log"]}
    _require(len(log) == len(output["change_log"]) and set(log) == set(claims) - handled)
    for cid in reviewed_ids:
        log[cid] = {"claim_id": cid, "action": "revised", "reason": _REASON}
    output["change_log"] = [log[cid] for cid in claims]
    validate_final(output, list(claims), payload["source_ids"], payload["evidence_ids"], verification)
    _require(output["completion_status"] == "partial"
             and output["final_ppt"]["storyline"] == P9_STORYLINE_OMITTED)
    _require(not any(usage.get(field) for field in ("prompt_tokens", "completion_tokens", "total_tokens", "attempts")))
    _require(snapshot_digest(output) == review["output_sha256"])
    return output, usage


def review_audit(review):
    return {
        "version": review["version"],
        "manifest_sha256": snapshot_digest(review),
        "claim_ids": review["claim_ids"],
        "page_id": review["page_id"],
    }


def verify_reviewed_transition(result, review):
    audit = result.get("reviewed_p9_recovery")
    if audit is not None or review is not None:
        _require(review is not None and audit == review_audit(review))
        _require(snapshot_digest(result["data"]) == review["output_sha256"])
