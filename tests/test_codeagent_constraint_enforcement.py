from dataclasses import replace

import pytest

from app.db.models import CodeAgentAuditOutbox, CodeAgentToolCall
from app.services.codeagent_context import assemble_context
from app.services.codeagent_local_tools import LocalToolGateway
from app.services.codeagent_tool_gateway import ToolCallContext, ToolCallRequest, ToolPolicyGateway
from app.services.codeagent_verifier import check_turn_stop, verify_completion
from test_codeagent_tool_gateway import FakeMCP, _make_task, _request, db


def hard(predicate, value=True):
    return dict(constraint_id=f"id-{predicate}", predicate=predicate, value=value,
                status="active", hardness="hard", verbatim="private user instruction")


@pytest.mark.parametrize("tool", ["run_test", "run_build"])
def test_no_network_blocks_commands_without_proven_isolation(tool):
    from app.services.codeagent_tool_gateway import tool_constraint_violations
    context = ToolCallContext("task", "session", "local", (), "user", "user", "codeagent")
    request = ToolCallRequest("id", context, tool, {}, user_constraints=(hard("no_network"),))
    assert tool_constraint_violations(request, side_effect=True) == ("id-no_network",)


def test_prior_confirmation_cannot_override_recovered_constraint(db):
    task = _make_task(db, permission_tags=["public", "workspace:write"])
    mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=mcp)
    request = _request(task, tool_name="apply_patch",
                       arguments={"file_path": "b.py", "old_text": "1", "new_text": "2"})
    assert gateway.execute(request).status == "waiting_confirmation"
    observed = gateway.execute(replace(request, user_constraints=(hard("read_only"),), confirmation_token="previous"))
    assert observed.status == "permission_denied" and observed.result == {"constraint_ids": ["id-read_only"]}
    assert not mcp.calls


def test_gateway_enforces_constraints_even_after_policy_cache_hit(db):
    task = _make_task(db, permission_tags=["public", "workspace:write"])
    mcp = FakeMCP()
    gateway = ToolPolicyGateway(db=db, mcp_call=mcp)
    request = _request(task, tool_name="apply_patch",
                       arguments={"file_path": "b.py", "old_text": "1", "new_text": "2"})
    assert gateway.decide(request).permission_action == "ask"
    blocked = replace(request, user_constraints=(hard("only_modify", ["a.py"]),))
    for _ in range(2):
        observed = gateway.execute(blocked)
        assert observed.status == "permission_denied"
        assert observed.error_code == "USER_CONSTRAINT_BLOCKED"
        assert observed.result == {"constraint_ids": ["id-only_modify"]}
    assert db.query(CodeAgentToolCall).one().status == "denied"
    audit = db.query(CodeAgentAuditOutbox).filter_by(event_type="tool_policy.decided").one().payload
    assert audit["output_summary"]["constraint_ids"] == ["id-only_modify"]
    assert "private user instruction" not in str(audit)
    allowed = replace(blocked, arguments={**request.arguments, "file_path": "/mnt/user-data/./a.py"},
                      tool_call_id="allowed")
    assert gateway.execute(allowed).status == "waiting_confirmation"
    assert mcp.calls == []


@pytest.mark.parametrize(("name", "arguments", "constraint"), [
    ("apply_patch", {"file_path": "alembic/versions/a.py", "old_text": "a", "new_text": "b"},
     hard("no_migrations")),
    ("apply_patch", {"file_path": "a.py", "old_text": "a", "new_text": "b"}, hard("read_only")),
    ("web_search_engine", {"query": "status"}, hard("no_network")),
    ("log_query", {"limit": 5}, hard("time_window", ["12-01", "12-07"])),
    ("search_code", {"query": "status"}, hard("forbid_tool", "search_code")),
])
def test_user_denial_precedes_provider_and_approval(db, name, arguments, constraint):
    task = _make_task(db, permission_tags=["public", "workspace:write", "runtime:read"])
    request = replace(_request(task, tool_name=name, arguments=arguments), user_constraints=(constraint,))
    result = ToolPolicyGateway(db=db, mcp_call=lambda *_: pytest.fail("provider called")).execute(request)
    assert result.status == "permission_denied"
    assert result.result["constraint_ids"] == [constraint["constraint_id"]]


@pytest.mark.parametrize("constraint", [
    hard("only_modify", ["a.py"]), hard("read_only"), hard("ask_before_write"),
])
def test_local_constraint_blocks_create_before_writing(tmp_path, constraint):
    context = ToolCallContext("task", "session", "local", (), "user", "user", "codeagent")
    request = ToolCallRequest("id", context, "apply_patch",
                              {"file_path": "b.py", "operation": "create", "content": "bytes"},
                              user_constraints=(constraint,))
    gateway = LocalToolGateway(tmp_path)
    result = gateway.execute(request)
    assert result.status == "permission_denied"
    assert result.result["constraint_ids"] == [constraint["constraint_id"]]
    assert not list(tmp_path.iterdir())
    inactive = (dict(constraint, status="revoked"), dict(constraint, hardness="soft"))
    assert gateway.execute(replace(request, user_constraints=inactive)).status == "succeeded"


@pytest.mark.parametrize(("answer", "expected"), [
    ('{"a":1}', ()), ('```json\n{}\n```', ("id-json_only", "id-max_chars")),
    ('{"a":"xxxx"}', ("id-max_chars",)), ("NaN", ("id-json_only",)),
])
def test_direct_answer_must_meet_constraints_even_with_compacted_history(answer, expected):
    entries = (hard("json_only"), hard("max_chars", 10))
    context = assemble_context({"user_constraints": entries, "user_query": "answer",
                                "conversation_history": [{"role": "user", "content": "x" * 5000}]}, 500)
    assert context.user_constraints == entries
    result = check_turn_stop(context, answer, tool_observations=[], tool_claims=(), claimed_evidence_refs=[],
                             requested_tools=(), allow_partial=True, require_review=False, semantic_judge=None)
    assert result.accepted == (not expected)
    assert result.constraint_ids == expected


def test_required_test_needs_fresh_success_even_during_partial_delivery():
    context = assemble_context({"user_constraints": (hard("require_test"),)}, 500)
    successful = {"tool_name": "run_test", "status": "succeeded", "result": {"returncode": 0}}
    observations = [successful, {"tool_name": "apply_patch", "status": "succeeded",
                                 "result": {"changed_files": ["a.py"]}},
                    {"tool_name": "run_build", "status": "succeeded", "result": {"returncode": 0}}]
    rejected = verify_completion(context, "已完成", tool_observations=observations, allow_partial=True)
    assert not rejected.accepted and rejected.constraint_ids == ("id-require_test",)
    assert verify_completion(context, "已完成", tool_observations=observations + [successful],
                             allow_partial=True).accepted
