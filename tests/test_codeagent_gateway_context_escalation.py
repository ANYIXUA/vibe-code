from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.runtime import bind_runtime
from app.db.models import (
    CodeAgentAuditOutbox,
    CodeAgentBudgetRecord,
    CodeAgentTask,
    CodeAgentToolCall,
    ChatSession,
)
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_tool_gateway import (
    ToolCallContext,
    ToolCallRequest,
    ToolPolicyGateway,
)


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


class FakeMCP:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, tool_name: str, arguments: dict[str, object]) -> MCPToolResult:
        self.calls.append(tool_name)
        return MCPToolResult(
            tool_name=tool_name,
            payload=arguments,
            status="success",
            result={"status": "success", "summary": f"{tool_name} result"},
        )


def _task(db, *, tags: list[str] | None = None) -> CodeAgentTask:
    session = ChatSession(owner_username="alice", tenant_id="tenant-a")
    db.add(session)
    db.flush()
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="gateway trust",
        agent_name="general",
        tenant_id="tenant-a",
        permission_tags=list(tags or ["public"]),
    )
    db.add(task)
    db.commit()
    return task


def _request(
    task: CodeAgentTask,
    tool_name: str,
    arguments: dict[str, object],
    *,
    call_id: str,
) -> ToolCallRequest:
    return ToolCallRequest(
        tool_call_id=call_id,
        context=ToolCallContext(
            task_id=task.id,
            session_id=task.session_id,
            tenant_id=task.tenant_id,
            permission_tags=tuple(task.permission_tags),
            requested_by=task.requested_by,
            user_role="developer",
            agent_name=task.agent_name,
        ),
        tool_name=tool_name,
        arguments=arguments,
    )


def _contaminate(db, task: CodeAgentTask, *, call_id: str = "source-untrusted") -> None:
    db.add(
        CodeAgentToolCall(
            tenant_id=task.tenant_id,
            task_id=task.id,
            session_id=task.session_id,
            tool_call_id=call_id,
            requested_by=task.requested_by,
            agent_name=task.agent_name,
            tool_name="web_search_engine",
            permission_tags=list(task.permission_tags),
            status="succeeded",
            arguments_hash=call_id,
            normalized_arguments={"query": "external"},
            policy_version="test",
            permission_action="allow",
            result_summary={"summary": "external"},
            result_trust="untrusted",
        )
    )
    db.commit()


def _trust_runtime(bound_test_runtime, **updates):
    settings = bound_test_runtime.settings.model_copy(
        update={"codeagent_context_trust_enabled": True, **updates}
    )
    return replace(bound_test_runtime, settings=settings)


def _budget_runtime(bound_test_runtime, policy_path: Path):
    settings = bound_test_runtime.settings.model_copy(
        update={
            "codeagent_budgets_enabled": True,
            "budget_policy_path": str(policy_path),
        }
    )
    return replace(bound_test_runtime, settings=settings)


def _write_budget_policy(path: Path, *, on_exceed: str) -> None:
    path.write_text(
        json.dumps(
            {
                "version": "20260811-01",
                "buckets": [
                    {
                        "name": "search-calls",
                        "window": "task",
                        "limit": 1,
                        "unit": "count",
                        "on_exceed": on_exceed,
                        "contributors": [{"tools": ["search_code"]}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def test_untrusted_context_changes_static_t3_allow_to_deny(
    postgres_test_session,
    bound_test_runtime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = postgres_test_session
    task = _task(db, tags=["public", "workspace:write"])
    _contaminate(db, task)
    fake = FakeMCP()
    monkeypatch.setattr(
        "app.services.codeagent_tool_gateway.resolve_role_tool_access",
        lambda *args: SimpleNamespace(
            action="allow", domain="workspace_write", reason="static allow"
        ),
    )
    monkeypatch.setattr(
        "app.services.codeagent_tool_gateway.evaluate_permission_tags",
        lambda *args: SimpleNamespace(allowed=True, reason="tags allow"),
    )

    with bind_runtime(_trust_runtime(bound_test_runtime)):
        observation = ToolPolicyGateway(db=db, mcp_call=fake).execute(
            _request(
                task,
                "apply_patch",
                {"file_path": "/mnt/user-data/app.py", "old_text": "a", "new_text": "b"},
                call_id="sensitive-write",
            )
        )

    assert observation.status == "permission_denied"
    assert observation.permission_action == "deny"
    assert observation.context_is_trusted is False
    assert observation.context_sensitive_origin == {
        "tool_call_id": "source-untrusted",
        "tool_name": "web_search_engine",
    }
    assert "source-untrusted" in observation.reason
    assert fake.calls == []


def test_untrusted_context_changes_static_t1_allow_to_ask(
    postgres_test_session,
    bound_test_runtime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = postgres_test_session
    task = _task(db)
    _contaminate(db, task)
    fake = FakeMCP()
    monkeypatch.setattr(
        "app.services.codeagent_tool_gateway.SENSITIVE_TOOLS",
        frozenset({"search_code"}),
    )

    with bind_runtime(_trust_runtime(bound_test_runtime)):
        observation = ToolPolicyGateway(db=db, mcp_call=fake).execute(
            _request(task, "search_code", {"query": "planner"}, call_id="sensitive-read")
        )

    assert observation.status == "waiting_confirmation"
    assert observation.permission_action == "ask"
    assert observation.requires_human_confirm is True
    assert observation.decision_escalated is True
    assert fake.calls == []


def test_existing_static_ask_is_not_changed_by_untrusted_context(postgres_test_session, bound_test_runtime) -> None:
    db = postgres_test_session
    task = _task(db, tags=["public", "workspace:write"])
    _contaminate(db, task)

    with bind_runtime(_trust_runtime(bound_test_runtime)):
        observation = ToolPolicyGateway(db=db, mcp_call=FakeMCP()).execute(
            _request(
                task,
                "apply_patch",
                {"file_path": "/mnt/user-data/app.py", "old_text": "a", "new_text": "b"},
                call_id="static-ask",
            )
        )

    assert observation.status == "waiting_confirmation"
    assert observation.permission_action == "ask"
    assert observation.decision_escalated is False


def test_enabled_missing_trusted_data_policy_denies_before_execution(
    postgres_test_session,
    bound_test_runtime,
    tmp_path: Path,
) -> None:
    db = postgres_test_session
    task = _task(db)
    fake = FakeMCP()
    runtime = _trust_runtime(
        bound_test_runtime,
        trusted_data_policy_path=str(tmp_path / "missing.json"),
    )

    with bind_runtime(runtime):
        observation = ToolPolicyGateway(db=db, mcp_call=fake).execute(
            _request(task, "search_code", {"query": "planner"}, call_id="missing-policy")
        )

    assert observation.status == "permission_denied"
    assert observation.error_code == "POLICY_UNAVAILABLE"
    assert fake.calls == []
    assert db.query(CodeAgentToolCall).count() == 0


def test_successful_result_is_classified_and_published(postgres_test_session, bound_test_runtime) -> None:
    db = postgres_test_session
    task = _task(db)
    fake = FakeMCP()

    with bind_runtime(_trust_runtime(bound_test_runtime)):
        observation = ToolPolicyGateway(db=db, mcp_call=fake).execute(
            _request(task, "web_search_engine", {"query": "security"}, call_id="web-1")
        )

    ledger = db.query(CodeAgentToolCall).filter_by(tool_call_id="web-1").one()
    classified = db.query(CodeAgentAuditOutbox).filter_by(event_type="tool_result_classified").one()
    assert observation.status == "succeeded"
    assert observation.trust == "untrusted"
    assert ledger.result_trust == "untrusted"
    assert classified.payload["output_summary"]["result_trust"] == "untrusted"
    assert fake.calls == ["web_search_engine"]


def test_blocked_classification_replaces_result_before_model_observation(
    postgres_test_session,
    bound_test_runtime,
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "trusted.json"
    policy_path.write_text(
        json.dumps(
            {
                "version": "20260811-01",
                "default_result_trust": "untrusted",
                "tools": [
                    {
                        "tool": "web_search_engine",
                        "result_trust": "blocked",
                        "reason": "external result prohibited",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    db = postgres_test_session
    task = _task(db)

    with bind_runtime(
        _trust_runtime(
            bound_test_runtime,
            trusted_data_policy_path=str(policy_path),
        )
    ):
        observation = ToolPolicyGateway(db=db, mcp_call=FakeMCP()).execute(
            _request(task, "web_search_engine", {"query": "security"}, call_id="blocked-1")
        )

    ledger = db.query(CodeAgentToolCall).filter_by(tool_call_id="blocked-1").one()
    assert observation.status == "blocked"
    assert observation.result == {
        "status": "blocked",
        "summary": "Tool result was blocked by the trusted-data policy.",
    }
    assert ledger.status == "succeeded"
    assert ledger.result_trust == "blocked"


def test_budget_overage_uses_existing_confirmation_and_resumes_same_call(
    postgres_test_session,
    bound_test_runtime,
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "budget.json"
    _write_budget_policy(policy_path, on_exceed="require_approval")
    db = postgres_test_session
    task = _task(db)
    fake = FakeMCP()
    runtime = _budget_runtime(bound_test_runtime, policy_path)

    with bind_runtime(runtime):
        gateway = ToolPolicyGateway(db=db, mcp_call=fake)
        first = gateway.execute(
            _request(task, "search_code", {"query": "one"}, call_id="search-1")
        )
        waiting_request = _request(
            task,
            "search_code",
            {"query": "two"},
            call_id="search-2",
        )
        waiting = gateway.execute(waiting_request)
        approved = ToolPolicyGateway(
            db=db,
            mcp_call=fake,
            confirmation_validator=lambda request, ledger: True,
        ).execute(replace(waiting_request, confirmation_token="approved-token"))

    assert first.status == "succeeded"
    assert waiting.status == "waiting_confirmation"
    assert waiting.permission_action == "ask"
    assert waiting.error_code == "BUDGET_APPROVAL_REQUIRED"
    assert waiting.budget["exceeded"][0]["used"] == 1
    assert waiting.budget["exceeded"][0]["limit"] == 1
    assert approved.status == "succeeded"
    assert approved.budget_approved is True
    assert fake.calls == ["search_code", "search_code"]
    assert db.query(CodeAgentBudgetRecord).count() == 2
    assert db.query(CodeAgentAuditOutbox).filter_by(event_type="budget_approved").count() == 1


def test_budget_hard_limit_denies_without_mcp_execution(
    postgres_test_session,
    bound_test_runtime,
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "budget.json"
    _write_budget_policy(policy_path, on_exceed="deny")
    db = postgres_test_session
    task = _task(db)
    fake = FakeMCP()

    with bind_runtime(_budget_runtime(bound_test_runtime, policy_path)):
        gateway = ToolPolicyGateway(db=db, mcp_call=fake)
        gateway.execute(
            _request(task, "search_code", {"query": "one"}, call_id="search-1")
        )
        denied = gateway.execute(
            _request(task, "search_code", {"query": "two"}, call_id="search-2")
        )

    assert denied.status == "permission_denied"
    assert denied.permission_action == "deny"
    assert denied.error_code == "BUDGET_EXCEEDED"
    assert fake.calls == ["search_code"]
    assert db.query(CodeAgentBudgetRecord).count() == 1
