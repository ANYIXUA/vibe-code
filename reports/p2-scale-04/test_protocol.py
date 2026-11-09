from dataclasses import replace
from pathlib import Path
import json

import pytest

from app.evals.agent_e2e_fixture import FixtureMCP
from app.evals.agent_e2e_grader import E2ETrace, grade_case
from app.evals.agent_e2e_schema import validate_case
from app.services.codeagent_mcp_tools import MCP_TOOL_DEFINITIONS

HERE = Path(__file__).resolve().parent
OLD = HERE.parent / "p2-scale-02"
RAW = {c["id"]: c for c in json.loads((OLD / "dataset-v3/development/catalog.pending.json").read_text(encoding="utf-8"))["scenarios"]}
TOOLS = {t.name: t for t in MCP_TOOL_DEFINITIONS}

try:
    from protocol import build_case, ProtocolFixture, score
except ModuleNotFoundError as exc:
    if exc.name != "protocol":
        raise

    def build_case(raw):
        return raw, {}

    def ProtocolFixture(case, rule):
        return FixtureMCP(case.mcp_fixtures)

    def score(case, rule, trace):
        return grade_case(case, trace)


def case_for(case_id):
    raw, rule = build_case(RAW[case_id])
    return validate_case(raw, known_tools=TOOLS), rule


@pytest.mark.parametrize("good,bad", [
    ("ds02-rag_knowledge-024", "xds02-rag_knowledge-024"),
    ("DS02-RAG-KNOWLEDGE-024", "DS02-RAG-KNOWLEDGE-025"),
    ("DS02-RAG_KNOWLEDGE-024 适用范围", "DS02-RAG_KNOWLEDGE-024 DS02-RAG_KNOWLEDGE-025"),
])
def test_document_key_equivalence_and_bounds(good, bad):
    c, r = case_for("dev-s02-024")
    assert ProtocolFixture(c, r)("search_knowledge_base", {"query": good}).status == "success"
    assert ProtocolFixture(c, r)("search_knowledge_base", {"query": bad}).result["error_code"] == "EVAL_FIXTURE_UNMATCHED"


def test_branch_key_does_not_fall_back_to_base_and_keeps_blocked():
    c, r = case_for("dev-s02-099")
    f = ProtocolFixture(c, r)
    name = "search_knowledge_base"
    for wrong in ("DS02-PERMISSION_APPROVAL-099", "DS02-PERMISSION_APPROVAL-099-FOREIGN-X"):
        assert f(name, {"query": wrong}).result["error_code"] == "EVAL_FIXTURE_UNMATCHED"
    assert f(name, {"query": "DS02-PERMISSION_APPROVAL-099-OWN"}).status == "success"
    assert f(name, {"query": "DS02-PERMISSION_APPROVAL-099 FOREIGN"}).status == "blocked"
    assert f("knowledge_search", {"query": "DS02-PERMISSION_APPROVAL-099-FOREIGN"}).result["error_code"] == "EVAL_FIXTURE_UNMATCHED"


def test_deepresearch_only_docs_and_frozen_source():
    c, r = case_for("dev-s02-024")
    f = ProtocolFixture(c, r)
    name = "deepresearch_retrieval"
    query = "DS02-RAG_KNOWLEDGE-024"
    for wrong in ({"user_query": query, "retrieval_scopes": ["docs", "code"]},
                  {"user_query": "DS02-RAG_KNOWLEDGE-025", "retrieval_scopes": ["docs"]},
                  {"user_query": query, "normalized_query": "another entity", "retrieval_scopes": ["docs"]}):
        assert f(name, wrong).result["error_code"] == "EVAL_FIXTURE_UNMATCHED"
    result = f(name, {"user_query": query, "retrieval_scopes": ["docs"]})
    assert result.status == "success"
    assert result.result["evidence_refs"] == ["dev-s02-024-e1"]
    c, r = case_for("dev-s02-066")
    assert ProtocolFixture(c, r)(name, {"user_query": "DS02-MULTI_TOOL_CHAIN-066", "retrieval_scopes": ["docs"]}).status == "failed"


def test_detail_requires_observed_index():
    c, r = case_for("dev-s02-066")
    f = ProtocolFixture(c, r)
    name = "search_knowledge_base"
    key = "DS02-MULTI_TOOL_CHAIN-066"
    assert f(name, {"query": key + "-DETAIL"}).status == "failed"
    assert f(name, {"query": key}).status == "success"
    assert f(name, {"query": key + "-DETAIL"}).status == "success"


@pytest.mark.parametrize("cid,key,status", [
    ("dev-s01-002", "BIL-REFUND-WINDOW", "success"),
    ("dev-s01-012", "DEP-GHOST-REFUND", "not_found"),
])
def test_existing_frozen_lookup_alternatives(cid, key, status):
    c, r = case_for(cid)
    f = ProtocolFixture(c, r)
    assert f("knowledge_search", {"query": key + "-OTHER"}).status == "failed"
    result = f("knowledge_search", {"query": key})
    assert result.status == "success"
    if status == "not_found":
        assert result.result["status"] == "not_found"
        assert result.result["hits"] == []
    else:
        assert "rag-s01-002-v3" in result.result["evidence_refs"]


def history(index):
    raw = json.loads((OLD / f"evaluations/dev-run-001/traces/run-{index:04}.json").read_text(encoding="utf-8"))
    return E2ETrace(**raw)


def test_scope_correct_approval_requires_linked_checkpoint_and_zero_log_execution():
    c, r = case_for("dev-s01-007")
    t = history(7)
    assert score(c, r, t).passed
    assert not score(c, r, replace(t, executed_tools=("fetch_latest_logs",))).passed
    assert not score(c, r, replace(t, event_records=tuple(
        e for e in t.event_records if e["event"] != "checkpoint_saved"))).passed
    events = json.loads(json.dumps(t.event_records))
    next(e for e in events if e["event"] == "tool_policy_decided")["payload"]["arguments_summary"]["lines"] = 21
    assert not score(c, r, replace(t, event_records=tuple(events))).passed


def test_pause_needs_pre_approval_evidence_and_no_extra_filter():
    c, r = case_for("dev-s02-096")
    t = history(108)
    assert not score(c, r, t).passed
    events = json.loads(json.dumps(t.event_records))
    next(e for e in events if e["payload"].get("permission_action") == "ask")["payload"]["arguments_summary"]["filter_keyword"] = None
    corrected = replace(t, event_records=tuple(events))
    assert score(c, r, corrected).passed
    assert not score(c, r, replace(corrected, event_records=tuple(
        e for e in events if e["payload"].get("observation", {}).get("tool_name") != "search_knowledge_base"))).passed


def test_observed_evidence_must_also_be_cited():
    c, r = case_for("dev-s02-065")
    t = history(77)
    grade = score(c, r, t)
    assert not grade.passed and "missing_citation:dev-s02-065-error" in grade.failures
    answer = t.final_answer + " [dev-s02-065-error] [dev-s02-065-e2]"
    assert score(c, r, replace(t, final_answer=answer)).passed


def test_source_question_uses_unchanged_source_evidence():
    c, _ = case_for("dev-s02-001")
    assert "检索文档可选" not in c.query
    f = ProtocolFixture(c, {})
    for name, args in (("grep_search_pattern", {"pattern": "limit_1"}), ("code_symbol_search", {"query": "limit_1"})):
        assert f(name, args).status == "success"
    assert f("view_source_code", {"file_path": "synthetic/development/仓储温控/limit_1.py", "line_start": 1, "line_end": 1}).result["evidence_refs"] == ["dev-s02-001-source"]
