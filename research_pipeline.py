"""Shared deterministic retrieval/screening orchestration for research tasks."""

from __future__ import annotations

import os

from retrieval import search_all, search_patsnap_literature
from research_sources import (
    merge_search_results,
    plan_patsnap_queries,
    plan_search_queries,
    screen_sources_with_quality,
    validate_source_query_review,
)


def search_and_screen_sources(
    workflow,
    *,
    topic,
    plan,
    tier="fast",
    supplement=True,
    candidate_records=None,
    previous_queries=(),
    patent_client=None,
    environ=None,
    search_fn=None,
    patsnap_search_fn=None,
    source_query_review=None,
):
    """Run planned retrieval, source screening, enrichment, and quality gates.

    The function has no HTTP or task-store dependencies, so local HTTP and
    background SCF execution can share exactly the same research rules. Network
    providers and environment are injectable for deterministic offline tests.
    """
    if not isinstance(topic, str) or not 2 <= len(topic.strip()) <= 500:
        raise ValueError("检索主题无效")
    if not isinstance(plan, dict) or not plan:
        raise ValueError("检索规划无效")
    if tier not in ("fast", "deep"):
        raise ValueError("检索版本无效")
    if not isinstance(previous_queries, (list, tuple)) or any(not isinstance(item, str) for item in previous_queries):
        raise ValueError("已有检索式必须是字符串列表")
    if source_query_review is not None:
        if candidate_records is None:
            raise ValueError("审核补搜约束只能用于已有候选来源")
        source_query_review = validate_source_query_review(source_query_review)

    search_fn = search_fn or search_all
    patsnap_search_fn = patsnap_search_fn or search_patsnap_literature
    environ = os.environ if environ is None else environ
    topic = topic.strip()

    results = []
    if candidate_records is not None:
        if not isinstance(candidate_records, list) or any(not isinstance(item, dict) for item in candidate_records):
            raise ValueError("候选来源必须是对象列表")
        sources = {"query": "planned", "queries": list(previous_queries or []),
                   "records": candidate_records, "errors": []}
    else:
        queries = plan_search_queries(plan, topic)
        for index, query in enumerate(queries):
            results.append(search_fn(
                query,
                per_source=4,
                patent_client=patent_client if index == 0 else None,
                include_patsnap=False,
            ))

    if candidate_records is None and environ.get("PATSNAP_API_KEY", "").strip():
        detail_cache = {}
        for query in plan_patsnap_queries(plan, topic):
            try:
                results.append({
                    "query": "Patsnap: " + query,
                    "records": patsnap_search_fn(query, 2, detail_cache=detail_cache),
                    "errors": [],
                })
            except Exception as exc:
                results.append({
                    "query": "Patsnap: " + query,
                    "records": [],
                    "errors": [{"source": "Patsnap", "error": type(exc).__name__}],
                })

    if candidate_records is None:
        sources = merge_search_results(results, 24 if tier == "deep" else 12, distribute=True)
    screening, usage, candidates, search_update = screen_sources_with_quality(
        workflow, topic, plan, sources["records"], tier,
        queries=sources["queries"], supplement=supplement,
        search_fn=search_fn, patsnap_search_fn=patsnap_search_fn, environ=environ,
        source_query_review=source_query_review,
    )
    sources["records"] = candidates
    if search_update:
        sources = {**search_update, "errors": sources["errors"] + search_update["errors"]}
    return {"sources": sources, "screening": screening, "usage": usage,
            "supplemental_search": search_update is not None}


__all__ = ["search_and_screen_sources"]
