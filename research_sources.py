"""Shared retrieval planning and source-quality rules for every delivery path."""

import os
import re
from copy import deepcopy
from itertools import zip_longest

from retrieval import (hydrate_frontiers_full_text, merge_source_records, search_all,
                       search_europe_pmc, search_patsnap_literature)
from workflow_validation import validate_screen


def _phrases(value):
    if isinstance(value, str):
        text = value.strip().replace('"', "")
        return [text] if 3 <= len(text) <= 100 and re.search(r"[A-Za-z]{3}", text) else []
    if isinstance(value, list):
        return [phrase for item in value for phrase in _phrases(item)]
    return []


def validate_core_terms(search_concepts, *, required=False):
    """Validate fresh planner anchors while leaving stored legacy plans loadable."""
    if not isinstance(search_concepts, dict):
        if required:
            raise ValueError("新规划必须提供检索主体锚点")
        return []
    raw = search_concepts.get("core_terms")
    if raw is None:
        if required:
            raise ValueError("新规划必须提供core_terms检索主体锚点")
        return []
    if not isinstance(raw, list) or not 1 <= len(raw) <= 2:
        raise ValueError("core_terms必须包含1—2个英文短语")
    anchors = []
    for item in raw:
        if not isinstance(item, str) or not 3 <= len(item.strip()) <= 100:
            raise ValueError("core_terms必须是简短英文短语")
        if any(ord(char) < 32 for char in item):
            raise ValueError("core_terms不能包含控制字符")
        phrase = " ".join(item.split())
        if not re.search(r"[A-Za-z]{3}", phrase):
            raise ValueError("core_terms必须是英文研究锚点")
        if re.search(r"\b(?:AND|OR|NOT)\b|[()]{1,2}", phrase, re.I):
            raise ValueError("core_terms不能是长布尔检索式")
        anchors.append(phrase)
    return anchors


def plan_search_queries(plan, fallback, *, supplement=False, limit=6):
    """Give each story group a search chance; keep a shared topic anchor."""
    groups = plan.get("search_concepts", {}) if isinstance(plan, dict) else {}
    if not isinstance(groups, dict):
        groups = {}
    core = _phrases(groups.get("core_terms", []))
    queries = []
    if len(core) >= 2:
        anchor = " AND ".join('"%s"' % term for term in core[:3])
        if not supplement:
            queries.append(anchor)
        for name, terms in groups.items():
            if name == "core_terms":
                continue
            phrases = _phrases(terms)
            if phrases:
                detail = phrases[1] if supplement and len(phrases) > 1 else phrases[0]
                queries.append('"%s" AND "%s" AND (%s)' % (core[0], core[1], detail))
    elif len(core) == 1:
        if not supplement:
            queries.append('"%s"' % core[0])
        for name, terms in groups.items():
            if name in ("core_terms", "patsnap_terms"):
                continue
            phrases = _phrases(terms)
            if phrases:
                detail = phrases[1] if supplement and len(phrases) > 1 else phrases[0]
                queries.append('"%s" AND "%s"' % (core[0], detail))
    else:
        for terms in groups.values():
            phrases = _phrases(terms)
            if phrases:
                queries.append(phrases[1] if supplement and len(phrases) > 1 else phrases[0])
    if len(core) == 1 and not queries:
        queries.append('"%s"' % core[0])
    return list(dict.fromkeys(queries))[:limit] or [fallback]


def plan_patsnap_queries(plan, fallback, *, supplement=False, limit=2):
    """Build short natural-language queries for Patsnap, not PubMed syntax."""
    concepts = plan.get("search_concepts", {}) if isinstance(plan, dict) else {}
    if not isinstance(concepts, dict):
        concepts = {}
    explicit = _phrases(concepts.get("patsnap_terms", []))
    if not explicit:
        core = _phrases(concepts.get("core_terms", []))
        details = []
        for key, value in concepts.items():
            if key not in ("core_terms", "patsnap_terms"):
                details.extend(_phrases(value))
        explicit = core[:2] + details[:1]
    if supplement and len(explicit) > 1:
        explicit = explicit[1:]
    return list(dict.fromkeys(explicit))[:limit] or [str(fallback).strip()]


def _query_key(query):
    return " ".join(query.casefold().split())


def _query_has_anchor(query, anchors):
    key = _query_key(query)
    return any(re.search(r"(?<![a-z])" + re.escape(_query_key(anchor)) + r"(?![a-z])", key)
               for anchor in anchors)


def _reviewed_anchor_phrases(reviewed_anchors):
    if not isinstance(reviewed_anchors, (list, tuple)):
        return []
    anchors = []
    for item in reviewed_anchors[:2]:
        phrases = _phrases(item)
        if len(phrases) != 1 or re.search(r"\b(?:AND|OR|NOT)\b|[()]{1,2}", phrases[0], re.I):
            continue
        anchors.append(phrases[0])
    return anchors


def _reviewed_query_contract(source_query_review):
    if not isinstance(source_query_review, dict):
        raise ValueError("审核检索约束必须是对象")
    if "version" in source_query_review and (type(source_query_review["version"]) is not int or source_query_review["version"] != 1):
        raise ValueError("审核检索约束版本无效")
    raw_anchors = source_query_review.get("anchors")
    raw_queries = source_query_review.get("queries")
    if not isinstance(raw_anchors, list) or not 1 <= len(raw_anchors) <= 2:
        raise ValueError("审核检索约束必须包含一至两个英文主题锚")
    if any(not isinstance(anchor, str) or not anchor.isascii() or not anchor.isprintable()
           or re.search(r"\b(?:AND|OR|NOT)\b|[\"()\[\]:]", anchor, re.I)
           for anchor in raw_anchors):
        raise ValueError("审核检索主题锚必须是无检索操作符的英文短语")
    anchors = _reviewed_anchor_phrases(raw_anchors)
    if len({_query_key(anchor) for anchor in anchors}) != len(raw_anchors):
        raise ValueError("审核检索主题锚不得无效或重复")
    if not isinstance(raw_queries, list) or not 1 <= len(raw_queries) <= 2:
        raise ValueError("审核检索必须提供一至两条英文检索式")
    queries = []
    for raw in raw_queries:
        if not isinstance(raw, str) or not 3 <= len(raw.strip()) <= 240:
            raise ValueError("审核检索式长度无效")
        if not raw.isascii() or not raw.isprintable():
            raise ValueError("审核检索式必须使用可打印的英文字符")
        query = " ".join(raw.split())
        if not re.search(r"[A-Za-z]{3}", query) or _query_key(query).startswith("patsnap:"):
            raise ValueError("审核检索式必须包含英文词")
        if not _query_has_anchor(query, anchors):
            raise ValueError("审核检索式必须逐词匹配至少一个审核主题锚")
        queries.append(query)
    if len({_query_key(query) for query in queries}) != len(queries):
        raise ValueError("审核检索式不得重复")
    return anchors, queries


def validate_source_query_review(source_query_review):
    """Validate the trusted offline/ops review envelope before provider calls."""
    anchors, queries = _reviewed_query_contract(source_query_review)
    return {"version": 1, "anchors": anchors, "queries": queries}


def plan_supplemental_queries(plan, topic, previous_queries, *, reviewed_anchors=None, reviewed_queries=None):
    """Use at most two new queries and keep an anchor from the approved topic."""
    used = {_query_key(query) for query in previous_queries if isinstance(query, str)}
    if reviewed_queries is not None:
        _, reviewed = _reviewed_query_contract({"anchors": reviewed_anchors, "queries": reviewed_queries})
        return [query for query in reviewed if _query_key(query) not in used]
    used.update(map(_query_key, plan_search_queries(plan, topic)))
    alternate = plan_search_queries(plan, topic, supplement=True, limit=6)
    groups = plan.get("search_concepts", {})
    core = _phrases(groups.get("core_terms", [])) if isinstance(groups, dict) else []
    anchors = core[:2] or _reviewed_anchor_phrases(reviewed_anchors)
    if not anchors:
        return []
    if len(core) >= 2:
        details = [_phrases(terms) for name, terms in groups.items()
                   if name not in ("core_terms", "patsnap_terms")]
        broadened = ['"%s" AND "%s"' % (core[0], terms[0]) for terms in details if terms]
        broadened += ['"%s" AND "%s"' % (core[0], term) for term in core[1:3]]
    else:
        details = [_phrases(terms) for name, terms in groups.items()
                   if name not in ("core_terms", "patsnap_terms")]
        broadened = ['"%s" AND "%s"' % (anchors[0], terms[0]) for terms in details if terms]
    queries = []
    candidates = broadened + alternate if len(core) < 2 else alternate[:1] + broadened + alternate[1:]
    for query in candidates:
        if not _query_has_anchor(query, anchors):
            continue
        key = _query_key(query)
        if key not in used:
            queries.append(query)
            used.add(key)
        if len(queries) == 2:
            break
    return queries


def merge_search_results(results, limit=30, *, distribute=False):
    """Merge duplicate representations conservatively and retain source provenance."""
    batches = [result.get("records", []) for result in results]
    if distribute:
        # Give each query a chance before applying the candidate cap.
        batches = [sorted(batch, key=lambda record: bool(record.get("abstract") or record.get("full_text")),
                          reverse=True) for batch in batches]
        records = [record for row in zip_longest(*batches) for record in row if record is not None]
    else:
        records = [record for batch in batches for record in batch]
    merged = merge_source_records(records)
    return {
        "query": " | ".join(item.get("query", "") for item in results),
        "queries": [item.get("query", "") for item in results],
        "records": merged[:limit],
        "errors": [error for item in results for error in item.get("errors", [])],
    }


def _gate_rank(plan, candidates, kept, tier):
    gate = assess_source_quality(plan, candidates, {"decisions": kept}, tier)
    return (-len(gate["problems"]), -len(gate["uncovered_question_ids"]),
            min(gate["usable_count"], 10 if tier == "deep" else 8),
            min(gate["primary_count"], 3 if tier == "deep" else 2),
            bool(gate["full_text_count"]))


def _merge_screening(initial, extra, candidates, tier, plan):
    previous = {item["source_id"]: item for item in initial["decisions"]}
    updated = {item["source_id"]: item for item in extra["decisions"]}
    decisions = [dict(updated.get(record["source_id"]) or previous[record["source_id"]])
                 for record in candidates]
    open_issues = [issue for batch in (initial, extra) for issue in batch["summary"].get("open_issues", [])]
    combined = {**extra, "decisions": decisions,
                "summary": {**extra["summary"], "open_issues": list(dict.fromkeys(open_issues))}}
    return limit_screening_sources(combined, candidates, tier, plan)


def limit_screening_sources(screening, candidates, tier, plan):
    """Choose from model-approved keeps while retaining the quality requirements."""
    decisions = screening["decisions"]
    usable = {item["source_id"] for item in candidates if item.get("abstract") or item.get("full_text")}
    keep_max = 12 if tier == "deep" else 8
    kept = sorted((item for item in decisions if item["status"] == "keep"), key=lambda item: (
        item["source_id"] in usable,
        item.get("relevance_score", 0), item.get("priority") == "high",
    ), reverse=True)
    selected, overflow = kept[:keep_max], kept[keep_max:]
    score = _gate_rank(plan, candidates, selected, tier)
    # Preserve prior keeps unless a replacement improves a failed requirement.
    while overflow and score[0] < 0:
        best = None
        for index, item in enumerate(selected):
            for position, incoming in enumerate(overflow):
                trial = selected[:index] + [incoming] + selected[index + 1:]
                rank = _gate_rank(plan, candidates, trial, tier)
                if rank > score and (best is None or rank > best[0]):
                    best = rank, index, position
        if best is None:
            break
        score, index, position = best
        selected[index], overflow[position] = overflow[position], selected[index]
    for item in overflow:
        item.update(status="reserve", reason="合并补搜结果后已达本版本保留上限。")
    return validate_screen(screening, [item["source_id"] for item in candidates], keep_max)


def _screening_inputs(record):
    return tuple(record.get(key) for key in (
        "title", "abstract", "year", "access", "publication_types", "source_type", "publication_level",
    ))


def _preserve_screened_source_ids(before, merged):
    selected = {record["source_id"] for record in merged}
    for record in merged:
        source_id = record["source_id"]
        if source_id in before:
            continue
        aliases = {item.get("source_id") for item in record.get("source_records", [])}
        previous = (aliases & before.keys()) - selected
        if len(previous) == 1:
            record["source_id"] = previous.pop()
            selected.add(record["source_id"])
    return merged


def screen_sources_with_quality(workflow, topic, plan, candidates, tier="fast", queries=None, *,
                                supplement=True, search_fn=None, patsnap_search_fn=None, environ=None,
                                prior_screening=None, source_query_review=None):
    """Run the same screening, enrichment and supplement policy in local and cloud paths."""
    search_fn = search_fn or search_all
    patsnap_search_fn = patsnap_search_fn or search_patsnap_literature
    environ = os.environ if environ is None else environ
    validated_review = None
    if source_query_review is not None:
        anchors, reviewed = _reviewed_query_contract(source_query_review)
        validated_review = {"anchors": anchors, "queries": reviewed}
    if not isinstance(candidates, list):
        raise ValueError("候选资料必须是列表")
    if prior_screening is not None:
        output = {key: deepcopy(prior_screening[key]) for key in
                  ("screening_version", "topic", "decisions", "summary")}
        validate_screen(output, [item["source_id"] for item in candidates], 12 if tier == "deep" else 8)
        usage = {key: 0 for key in ("prompt_tokens", "completion_tokens", "total_tokens", "attempts")}
    elif candidates:
        output, usage = workflow.screen_sources(topic, plan, candidates, tier)
    else:
        output = {"screening_version": "P3-batched-1.0", "topic": topic, "decisions": [],
                  "summary": {"candidate_count": 0, "keep_count": 0, "reserve_count": 0,
                              "drop_count": 0, "open_issues": ["首轮未检索到可筛选来源"]}}
        usage = {key: 0 for key in ("prompt_tokens", "completion_tokens", "total_tokens", "attempts")}
    if prior_screening is not None and prior_screening.get("full_text_enrichment"):
        enrichment = deepcopy(prior_screening["full_text_enrichment"])
    else:
        candidates, enrichment = enrich_kept_open_full_text(candidates, output)
    quality = assess_source_quality(plan, candidates, output, tier)
    search_update = None
    if supplement and not quality["passed"]:
        previous_queries = list(queries or [])
        review = validated_review or {}
        extra_queries = plan_supplemental_queries(
            plan, topic, previous_queries,
            reviewed_anchors=review.get("anchors"),
            reviewed_queries=review.get("queries") if review else None,
        )
        if not extra_queries:
            diagnostic = {"code": "no_confirmed_query_anchors",
                          "message": "未找到可确认的研究主体锚点，未发起补搜。"}
            output["retrieval_planning"] = diagnostic
            output["quality_gate"] = quality
            output["full_text_enrichment"] = enrichment
            return output, usage, candidates, {
                "topic": topic, "records": candidates, "queries": previous_queries,
                "errors": [], "diagnostic": diagnostic,
            }
        if extra_queries:
            extra_results = [search_fn(item, per_source=4, include_patsnap=False)
                             for item in extra_queries]
            if source_query_review is None and environ.get("PATSNAP_API_KEY", "").strip():
                known = set(map(_query_key, previous_queries))
                known.update(_query_key("Patsnap: " + query) for query in plan_patsnap_queries(plan, topic))
                for patsnap_query in plan_patsnap_queries(plan, topic, supplement=True, limit=1):
                    label = "Patsnap: " + patsnap_query
                    if _query_key(label) in known:
                        continue
                    try:
                        extra_results.append({"query": label, "records": patsnap_search_fn(patsnap_query, 1),
                                              "errors": []})
                    except Exception as exc:
                        extra_results.append({"query": label, "records": [],
                                              "errors": [{"source": "Patsnap", "error": type(exc).__name__}]})
            search_update = merge_search_results(
                [{"query": "previous", "records": candidates, "errors": []}] + extra_results,
                len(candidates) + sum(len(batch.get("records", [])) for batch in extra_results))
            search_update["queries"] = list(dict.fromkeys(previous_queries + [item["query"] for item in extra_results]))
            search_update["query"] = " | ".join(search_update["queries"])
            before = {item["source_id"]: _screening_inputs(item) for item in candidates}
            candidates = _preserve_screened_source_ids(before, search_update["records"])
            prior_kept = {item["source_id"] for item in output["decisions"] if item["status"] == "keep"}
            candidates = sorted(candidates, key=lambda record: (
                record["source_id"] in prior_kept,
                record["source_id"] not in before and bool(record.get("abstract") or record.get("full_text")),
                bool(record.get("abstract") or record.get("full_text")),
            ), reverse=True)[:30]
            changed = [item for item in candidates if before.get(item["source_id"]) != _screening_inputs(item)]
            if changed:
                extra, additional_usage = workflow.screen_sources(topic, plan, changed, tier)
                hydrated, additional_enrichment = enrich_kept_open_full_text(changed, extra)
                hydrated_by_id = {item["source_id"]: item for item in hydrated}
                candidates = [hydrated_by_id.get(item["source_id"], item) for item in candidates]
                enrichment["lookups"] += additional_enrichment["lookups"]
                enrichment["publisher_lookups"] = enrichment.get("publisher_lookups", 0) + additional_enrichment.get("publisher_lookups", 0)
                enrichment["enriched_source_ids"].extend(additional_enrichment["enriched_source_ids"])
                enrichment["errors"].extend(additional_enrichment["errors"])
                for key in ("prompt_tokens", "completion_tokens", "total_tokens", "attempts"):
                    usage[key] = usage.get(key, 0) + additional_usage.get(key, 0)
            else:
                extra = {**output, "decisions": []}
            if changed or len(before) != len(candidates):
                output = _merge_screening(output, extra, candidates, tier, plan)
            quality = assess_source_quality(plan, candidates, output, tier)
    output["quality_gate"] = quality
    output["full_text_enrichment"] = enrichment
    if search_update:
        search_update["topic"] = topic
        search_update["records"] = candidates
    return output, usage, candidates, search_update


def _primary(record):
    types = " ".join(record.get("publication_types") or []).lower()
    title = str(record.get("title") or "").lower()
    if re.search(r"\breview\b|meta.analysis|perspective|editorial|commentary|news", types + " " + title):
        return False
    if not (record.get("abstract") or record.get("full_text")):
        return False
    return bool(re.search(r"clinical trial|randomized|cohort|case.control|observational|research article|journal article", types))


def assess_source_quality(plan, records, screening, tier="deep"):
    by_id = {item.get("source_id"): item for item in records}
    kept = [by_id[item["source_id"]] for item in screening.get("decisions", [])
            if item.get("status") == "keep" and item.get("source_id") in by_id]
    usable_ids = {item["source_id"] for item in kept if item.get("abstract") or item.get("full_text")}
    primary = [item for item in kept if item["source_id"] in usable_ids and _primary(item)]
    full_text = [item for item in kept if item["source_id"] in usable_ids and item.get("access") == "full_text"]
    question_ids = {item.get("question_id") for item in plan.get("questions", []) if isinstance(item, dict)}
    covered = {qid for item in screening.get("decisions", []) if item.get("status") == "keep" and item.get("source_id") in usable_ids
               for qid in item.get("question_ids", [])}
    gaps = sorted(question_ids - covered)
    problems = []
    minimum_sources = 10 if tier == "deep" else 8
    minimum_primary = 3 if tier == "deep" else 2
    if len(usable_ids) < minimum_sources:
        problems.append("可读来源少于本版本要求（%d条）" % minimum_sources)
    if len(primary) < minimum_primary:
        problems.append("可识别原始研究少于本版本要求（%d条）" % minimum_primary)
    if not full_text:
        problems.append("没有可读取的开放全文，无法充分核对研究方法和结果")
    if gaps:
        problems.append("研究问题缺少可读取来源：" + "、".join(gaps))
    return {"passed": not problems, "usable_source_ids": sorted(usable_ids),
            "usable_count": len(usable_ids), "primary_count": len(primary), "full_text_count": len(full_text),
            "uncovered_question_ids": gaps, "problems": problems}


def assess_evidence_quality(plan, evidence_records, tier="deep"):
    question_ids = {item.get("question_id") for item in plan.get("questions", []) if isinstance(item, dict)}
    covered = {qid for item in evidence_records for qid in item.get("question_ids", [])}
    gaps = sorted(question_ids - covered)
    problems = []
    if not evidence_records:
        problems.append("没有可提取证据")
    if gaps:
        problems.append("研究问题缺少直接提取证据：" + "、".join(gaps))
    return {"passed": not problems, "uncovered_question_ids": gaps, "problems": problems}


def enrich_kept_open_full_text(records, screening, max_lookups=8, max_publisher_lookups=4):
    """Resolve selected full text from Europe PMC or a supported publisher without a model call."""
    kept_ids = {item.get("source_id") for item in screening.get("decisions", []) if item.get("status") == "keep"}
    updated = [dict(item) for item in records]
    enriched = []
    errors = []
    lookups = 0
    publisher_lookups = 0
    for record in updated:
        pmid = str(record.get("pmid") or "").strip()
        if record.get("source_id") not in kept_ids or record.get("access") == "full_text":
            continue
        match = None
        if pmid and lookups < max_lookups:
            lookups += 1
            try:
                matches = search_europe_pmc("EXT_ID:%s AND SRC:MED" % pmid, 1)
                match = next((item for item in matches if str(item.get("pmid") or "") == pmid
                              and item.get("pmcid") and item.get("access") == "full_text"
                              and (not record.get("doi") or not item.get("doi") or str(record["doi"]).lower() == str(item["doi"]).lower())), None)
            except Exception as exc:
                errors.append({"source_id": record.get("source_id"), "error": type(exc).__name__})
        if match:
            merged = merge_source_records([record, match])
            if len(merged) == 1:
                record.update(merged[0], source_id=record["source_id"])
            for field in ("pmcid", "access", "url", "source"):
                record[field] = match[field]
            record["reading_scope"] = "full_text"
            if len(str(match.get("abstract") or "")) > len(str(record.get("abstract") or "")):
                record["abstract"] = match["abstract"]
            record["also_found_in"] = list(dict.fromkeys((record.get("also_found_in") or []) + ["Europe PMC"]))
            enriched.append(record["source_id"])
            continue
        if str(record.get("doi") or "").lower().startswith("10.3389/") and publisher_lookups < max_publisher_lookups:
            publisher_lookups += 1
            publisher = hydrate_frontiers_full_text(record)
            if publisher.get("access") == "full_text" and publisher.get("full_text"):
                record.update(publisher)
                enriched.append(record["source_id"])
            elif publisher.get("full_text_error"):
                errors.append({"source_id": record.get("source_id"), "error": publisher["full_text_error"]})
    return updated, {"lookups": lookups, "publisher_lookups": publisher_lookups, "enriched_source_ids": enriched, "errors": errors}
