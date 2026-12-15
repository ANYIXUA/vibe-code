"""Soak-test doubles injected without modifying CodeAgent source.

Activated only when SOAK_ENABLED=1. Loaded in the worker process directly and
in the MCP server subprocess via sitecustomize (PYTHONPATH inheritance).

- Registers a `slow_probe` MCP tool (definition + handler + evidence contract)
  that sleeps SOAK_SLEEP_SECONDS, records attempt/completion rows in the soak
  counter table, and returns ~8KB of unique evidence per step.
- Maps slow_probe to the code_docs RBAC domain and allows it for the general
  agent profile (role permission comes from the soak RBAC policy file).
- Optionally turns one step into an ask/confirmation gate (SOAK_ASK_STEP).
- Injects a scripted fake model into AgentRuntime when no model is supplied.
  The fake model derives its step from the counter table (not from message
  history, which context compression may truncate), so it is restart-safe.
"""
from __future__ import annotations

import importlib.abc
import importlib.machinery
import os
import re
import sys
import time


def _counter_conn():
    import psycopg

    return psycopg.connect(os.environ["SOAK_DSN"], connect_timeout=10)


def _slow_probe_handler(payload):
    step = int(payload["step"])
    run_label = str(payload.get("label") or os.environ.get("SOAK_RUN_LABEL", "unknown"))
    sleep_seconds = float(payload.get("sleep") or os.environ.get("SOAK_SLEEP_SECONDS", "30"))
    task_id = ""
    try:
        from app.services.model_governance import current_model_context

        task_id = current_model_context().task_id or ""
    except Exception:
        pass
    with _counter_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO soak_counter (run_label, task_id, step, phase) VALUES (%s,%s,%s,'attempt')",
                (run_label, task_id, step),
            )
        conn.commit()
    time.sleep(sleep_seconds)
    with _counter_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO soak_counter (run_label, task_id, step, phase) VALUES (%s,%s,%s,'completed')",
                (run_label, task_id, step),
            )
        conn.commit()
    marker = f"SOAK_STEP_DONE step={step} run={run_label}"
    padding = (f"soak-evidence-{step}-" * 400)[:8000]
    return {
        "status": "success",
        "summary": marker,
        "hits": [{"path": f"soak/step-{step}", "content": f"{marker} {padding}"}],
    }


def _patch_mcp_tools(module):
    if any(t.name == "slow_probe" for t in module.MCP_TOOL_DEFINITIONS):
        return
    from app.services.codeagent_evidence import EvidenceContract, EvidenceSelector

    definition = module.MCPToolDefinition(
        name="slow_probe",
        description="Soak-test slow probe: sleeps, then returns unique evidence for the step.",
        input_schema={
            "type": "object",
            "properties": {
                "step": {"type": "integer", "minimum": 1},
                "label": {"type": "string"},
                "sleep": {"type": "number", "minimum": 0},
            },
            "required": ["step"],
            "additionalProperties": False,
        },
        risk_tier="T1",
        max_result_bytes=65536,
        side_effect=True,
        evidence_contract=EvidenceContract(
            "soak-v1",
            (
                EvidenceSelector(
                    ("hits",),
                    fields=("path", "content"),
                    required=("path", "content"),
                    field_types=(("path", "string"), ("content", "string")),
                ),
            ),
        ),
    )
    module.MCP_TOOL_DEFINITIONS.append(definition)
    module._TOOL_HANDLERS["slow_probe"] = _slow_probe_handler


def _patch_rbac(module):
    module.TOOL_DOMAINS["slow_probe"] = "code_docs"
    original = module.list_agent_profiles

    def list_agent_profiles(*args, **kwargs):
        profiles = original(*args, **kwargs)
        for profile in profiles:
            if profile.get("name") == "general":
                tools = dict(profile.get("tools") or {})
                tools["slow_probe"] = "allow"
                profile["tools"] = tools
        return profiles

    module.list_agent_profiles = list_agent_profiles


def _patch_opencode(module):
    from dataclasses import replace

    original = module.get_agent_profile

    def get_agent_profile(agent_name=None, config=None):
        profile = original(agent_name, config)
        tools = dict(profile.tools)
        tools["slow_probe"] = "allow"
        return replace(profile, tools=tools)

    module.get_agent_profile = get_agent_profile


def _patch_gateway(module):
    ask_step = os.environ.get("SOAK_ASK_STEP", "").strip()
    if not ask_step:
        return
    from dataclasses import replace

    original_decide = module.ToolPolicyGateway.decide

    def decide(self, request):
        decision = original_decide(self, request)
        if (
            request.tool_name == "slow_probe"
            and decision.permission_action == "allow"
            and int((request.arguments or {}).get("step") or 0) == int(ask_step)
        ):
            return replace(
                decision,
                permission_action="ask",
                requires_human_confirm=True,
                reason="soak confirmation gate",
            )
        return decision

    module.ToolPolicyGateway.decide = decide


class _FakeModel:
    """Scripted model: slow_probe(step=n) until SOAK_STEPS, then finish."""

    def __init__(self):
        self.steps = int(os.environ.get("SOAK_STEPS", "15"))
        self.delay = float(os.environ.get("SOAK_MODEL_DELAY", "2"))
        self.run_label = os.environ.get("SOAK_RUN_LABEL", "unknown")

    def _spec(self, messages):
        m = re.search(r"SOAKSPEC label=(\S+) steps=(\d+) sleep=([0-9.]+)", str(messages))
        if m:
            return m.group(1), int(m.group(2)), float(m.group(3))
        return self.run_label, self.steps, float(os.environ.get("SOAK_SLEEP_SECONDS", "30"))

    def _completed_steps(self, task_id, label=None):
        try:
            with _counter_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT COALESCE(MAX(step),0) FROM soak_counter "
                        "WHERE run_label=%s AND phase='completed'",
                        (label or self.run_label,),
                    )
                    return int(cur.fetchone()[0])
        except Exception:
            return 0

    def chat_json(self, **kwargs):
        return {"entities": []}

    def chat(self, **kwargs):
        from app.services.model_gateway import ModelChatResult

        return ModelChatResult(content="soak", model="soak-fake", raw={})

    def chat_with_tools(self, *, messages, tools, model=None):
        from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelToolCall
        from app.services.model_governance import current_model_context

        if self.delay:
            time.sleep(self.delay)
        task_id = ""
        try:
            task_id = current_model_context().task_id or ""
        except Exception:
            pass
        label, steps, sleep_s = self._spec(messages)
        done = self._completed_steps(task_id, label)
        if done >= steps:
            from app.services.codeagent_tool_claims import ToolExecutionClaim

            answer = f"SOAK_DONE run={label} steps={steps} all steps completed."
            return ModelAgentResponse(
                decision=AgentDecision(
                    action="finish",
                    reason_codes=("SOURCE_VERIFIED",),
                    evidence_refs=(f"tool:soak-call-{steps}",),
                    decision_summary="All soak steps completed.",
                    tool_call=None,
                    final_answer=answer,
                    tool_claims=(
                        ToolExecutionClaim(
                            text="all steps completed",
                            tool_name="slow_probe",
                            tool_call_id=f"soak-call-{steps}",
                            claim_type="succeeded",
                            evidence_refs=(f"tool:soak-call-{steps}",),
                        ),
                    ),
                ),
                model="soak-fake",
                raw={},
            )
        step = done + 1
        return ModelAgentResponse(
            decision=AgentDecision(
                action="call_tool",
                reason_codes=("NEED_TOOL",),
                evidence_refs=(),
                decision_summary=f"Run slow_probe step {step}.",
                tool_call=ModelToolCall(
                    id=f"soak-call-{step}", name="slow_probe",
                    arguments={"step": step, "label": label, "sleep": sleep_s}
                ),
                final_answer=None,
            ),
            model="soak-fake",
            raw={},
        )


def _patch_runtime(module):
    original_init = module.AgentRuntime.__init__

    def __init__(self, *args, **kwargs):
        if kwargs.get("model") is None:
            kwargs["model"] = _FakeModel()
        original_init(self, *args, **kwargs)

    module.AgentRuntime.__init__ = __init__


_PATCHES = {
    "app.services.codeagent_mcp_tools": _patch_mcp_tools,
    "app.services.codeagent_rbac": _patch_rbac,
    "app.services.opencode_agent_config": _patch_opencode,
    "app.services.codeagent_tool_gateway": _patch_gateway,
    "app.services.codeagent_agent_runtime": _patch_runtime,
}


class _PatchFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname not in _PATCHES:
            return None
        # Delegate to the remaining finders, then wrap the loader.
        for finder in sys.meta_path:
            if finder is self:
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None and spec.loader is not None:
                original_loader = spec.loader
                patch = _PATCHES[fullname]

                class _Loader(importlib.abc.Loader):
                    def create_module(self, spec):
                        return original_loader.create_module(spec)

                    def exec_module(self, module):
                        original_loader.exec_module(module)
                        patch(module)

                spec.loader = _Loader()
                return spec
        return None


def install():
    if os.environ.get("SOAK_ENABLED") != "1":
        return
    if not any(isinstance(f, _PatchFinder) for f in sys.meta_path):
        sys.meta_path.insert(0, _PatchFinder())
    # Patch anything already imported.
    for name, patch in _PATCHES.items():
        module = sys.modules.get(name)
        if module is not None:
            patch(module)
