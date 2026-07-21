import pytest

from app.services.codeagent_context import assemble_context


def test_context_preserves_boundaries_plan_evidence_changes_and_tests_under_budget() -> None:
    state = {
        "user_query": "Fix Index syntax error and run tests",
        "tenant_id": "tenant-a",
        "permission_tags": ["public", "runtime:read"],
        "plan": [{"id": "step-1", "objective": "Inspect Index"}],
        "dynamic_decisions": [
            {"reason_codes": ["NEED_SOURCE"], "evidence_refs": ["src:app/main.py:10"]}
        ],
        "dynamic_observations": [
            {
                "tool_call_id": f"call-{index}",
                "tool_name": "run_tests" if index == 15 else "view_source_code",
                "status": "succeeded",
                "result": {
                    "summary": "tests passed" if index == 15 else "source inspected " + "x" * 500,
                    "file_path": "app/main.py",
                    "changed_files": ["app/main.py"] if index == 14 else [],
                    "citation": f"app/main.py:{index + 1}",
                },
            }
            for index in range(16)
        ],
        "conflicts": [{"left": "A", "right": "B"}],
        "unresolved_risks": ["production behavior not observed"],
    }

    context = assemble_context(state, budget=400)

    assert context.tenant_id == "tenant-a"
    assert context.permission_tags == ("public", "runtime:read")
    assert context.current_plan[0]["id"] == "step-1"
    assert "src:app/main.py:10" in context.evidence_refs
    assert "app/main.py" in context.changed_files
    assert context.test_results[0]["status"] == "succeeded"
    assert context.conflicts
    assert context.estimated_tokens <= 400
    assert context.compacted is True
    assert "x" * 200 not in str(context)


def test_context_never_drops_tenant_or_permission_tags_at_tiny_budget() -> None:
    context = assemble_context(
        {
            "user_query": "x" * 10000,
            "tenant_id": "tenant-critical",
            "permission_tags": ["public", "database:read"],
            "dynamic_observations": [{"result": {"blob": "z" * 10000}}],
        },
        budget=64,
    )

    assert context.tenant_id == "tenant-critical"
    assert context.permission_tags == ("public", "database:read")
    assert context.estimated_tokens <= 64


def test_context_extracts_structured_rag_retrieval_degradation() -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "tool_call_id": "call-rag",
                    "tool_name": "deepresearch_retrieval",
                    "status": "succeeded",
                    "result": {
                        "summary": "RAG unavailable; local keyword fallback used.",
                        "rag_status": "unavailable",
                        "rag_degradation_reason": "timeout",
                        "fallback_strategy": "local_keyword",
                    },
                }
            ],
        },
        budget=500,
    )

    assert context.retrieval_degradations == (
        {
            "status": "unavailable",
            "reason": "timeout",
            "fallback_strategy": "local_keyword",
        },
    )


def test_context_preserves_structured_fail_closed_fallback() -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "result": {
                        "rag_status": "unavailable",
                        "rag_degradation_reason": "internal timeout detail",
                        "fallback_strategy": "fail_closed",
                    }
                }
            ],
        },
        budget=500,
    )

    assert context.retrieval_degradations == (
        {
            "status": "unavailable",
            "reason": "internal timeout detail",
            "fallback_strategy": "fail_closed",
        },
    )


@pytest.mark.parametrize("budget", [80, 96, 112])
def test_context_compaction_never_drops_fail_closed_strategy(budget: int) -> None:
    context = assemble_context(
        {
            "user_query": "knowledge" * 1000,
            "dynamic_observations": [
                {
                    "result": {
                        "rag_status": "unavailable",
                        "rag_degradation_reason": "internal-" + "x" * 20_000,
                        "fallback_strategy": "fail_closed",
                    }
                }
            ],
        },
        budget=budget,
    )

    assert context.estimated_tokens <= budget
    assert context.retrieval_degradations[0]["status"] == "unavailable"
    assert context.retrieval_degradations[0]["fallback_strategy"] == "fail_closed"


def test_context_does_not_infer_rag_degradation_from_summary_text() -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "tool_call_id": "call-rag",
                    "tool_name": "deepresearch_retrieval",
                    "status": "succeeded",
                    "result": {
                        "summary": "RAG unavailable; local keyword fallback used.",
                    },
                }
            ],
        },
        budget=500,
    )

    assert context.retrieval_degradations == ()


def test_context_budget_compaction_preserves_latest_rag_degradation() -> None:
    context = assemble_context(
        {
            "user_query": "x" * 2000,
            "dynamic_observations": [
                {
                    "result": {
                        "rag_status": "degraded",
                        "rag_degradation_reason": "first",
                        "fallback_strategy": "vector_only",
                    }
                },
                {
                    "result": {
                        "rag_status": "unavailable",
                        "rag_degradation_reason": "last",
                        "fallback_strategy": "local_keyword",
                    }
                },
            ],
        },
        budget=100,
    )

    assert context.estimated_tokens <= 100
    assert context.retrieval_degradations == (
        {
            "status": "unavailable",
            "reason": "last",
            "fallback_strategy": "local_keyword",
        },
    )


def test_context_bounds_final_rag_degradation_metadata_under_budget() -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "result": {
                        "rag_status": "unavailable",
                        "rag_degradation_reason": "internal-" + "r" * 20_000,
                        "fallback_strategy": "local_keyword-" + "f" * 20_000,
                    }
                }
            ],
        },
        budget=160,
    )

    assert context.estimated_tokens <= 160
    assert context.retrieval_degradations[0]["status"] == "unavailable"
    assert len(context.retrieval_degradations[0]["reason"]) <= 128
    assert len(context.retrieval_degradations[0]["fallback_strategy"]) <= 128


@pytest.mark.parametrize("budget", [64, 80, 96, 112, 128])
def test_context_adaptively_compacts_rag_metadata_and_keeps_final_status(
    budget: int,
) -> None:
    context = assemble_context(
        {
            "user_query": "knowledge",
            "dynamic_observations": [
                {
                    "result": {
                        "rag_status": "degraded",
                        "rag_degradation_reason": "old-" + "r" * 20_000,
                        "fallback_strategy": "vector-" + "f" * 20_000,
                    }
                },
                {
                    "result": {
                        "rag_status": "unavailable",
                        "rag_degradation_reason": "final-" + "r" * 20_000,
                        "fallback_strategy": "local-" + "f" * 20_000,
                    }
                },
            ],
        },
        budget=budget,
    )

    assert context.estimated_tokens <= budget
    assert len(context.retrieval_degradations) == 1
    assert context.retrieval_degradations[0]["status"] == "unavailable"
