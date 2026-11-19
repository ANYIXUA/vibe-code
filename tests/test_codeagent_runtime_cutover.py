from __future__ import annotations

import pytest

pytestmark = pytest.mark.usefixtures("bound_test_runtime")

from dataclasses import replace
from pathlib import Path

from app.db.models import CURRENT_RUNTIME_VERSION, CodeAgentTask
from app.services.codeagent_agent_runtime import AgentRuntime

from test_codeagent_agent_runtime import _runtime_context


ROOT = Path(__file__).resolve().parents[1]


def test_dynamic_agent_is_the_only_current_runtime_and_legacy_is_fail_closed(postgres_test_session) -> None:
    _, _, request, runtime = _runtime_context(postgres_test_session)

    legacy = AgentRuntime(gateway=runtime.gateway).execute(
        replace(request, runtime_version="planner-executor-v1")
    )

    assert CURRENT_RUNTIME_VERSION == "dynamic-agent-v1"
    assert request.runtime_version == "dynamic-agent-v1"
    assert legacy.stop_reason == "unsupported_runtime_version"
    assert legacy.status == "failed"


def test_fixed_workflow_and_template_action_modules_are_removed() -> None:
    assert not (ROOT / "app" / "services" / "codeagent_workflow.py").exists()
    assert not (ROOT / "app" / "services" / "codeagent_plan_executor.py").exists()

    runtime_source = (ROOT / "app" / "services" / "codeagent_agent_runtime.py").read_text(
        encoding="utf-8"
    )
    route_source = (ROOT / "app" / "api" / "routes" / "code_agent.py").read_text(
        encoding="utf-8"
    )
    worker_source = (ROOT / "app" / "workers" / "codeagent_worker.py").read_text(
        encoding="utf-8"
    )

    assert "_actions_for_step" not in runtime_source
    assert "codeagent_workflow" not in runtime_source
    assert "planner-executor-v1" not in runtime_source
    assert "codeagent_workflow" not in route_source
    assert "CURRENT_RUNTIME_VERSION" in worker_source
    assert "runtime_version=getattr(task" in worker_source
    assert "planner-executor-v1" not in worker_source


def test_cutover_migration_changes_only_default_and_preserves_pinned_tasks() -> None:
    source = (
        ROOT / "alembic" / "versions" / "20260716_0005_dynamic_runtime_cutover.py"
    ).read_text(encoding="utf-8")

    assert 'server_default="dynamic-agent-v1"' in source
    assert "UPDATE codeagent_tasks SET runtime_version" not in source


def test_task_query_storage_matches_the_4000_character_api_contract() -> None:
    assert CodeAgentTask.__table__.c.topic.type.length == 4000

    source = (
        ROOT / "alembic" / "versions" / "20260716_0006_expand_codeagent_task_topic.py"
    ).read_text(encoding="utf-8")
    assert 'existing_type=sa.String(length=300)' in source
    assert 'type_=sa.String(length=4000)' in source
