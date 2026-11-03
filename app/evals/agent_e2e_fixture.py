"""One-shot deterministic MCP fixtures; no provider or sandbox calls."""
from __future__ import annotations

from app.evals.agent_e2e_schema import MCPFixture
from app.services.codeagent_mcp_tools import MCPToolResult


class FixtureMCP:
    """Only explicitly declared and not-yet-consumed Observations can be returned."""

    def __init__(self, fixtures: tuple[MCPFixture, ...]) -> None:
        self._remaining = list(fixtures)
        self._declared_tools = {fixture.tool_name for fixture in fixtures}
        self.invoked_tools: list[str] = []

    def __call__(self, tool_name: str, arguments: dict[str, object]) -> MCPToolResult:
        self.invoked_tools.append(tool_name)
        for index, fixture in enumerate(self._remaining):
            if fixture.tool_name != tool_name:
                continue
            if any(arguments.get(key) != value for key, value in fixture.arguments_match.items()):
                continue
            if any(not isinstance(arguments.get(key), str)
                   or text.casefold() not in arguments[key].casefold()
                   for key, text in fixture.arguments_contains.items()):
                continue
            self._remaining.pop(index)
            # The real gateway accepts only success/failed/blocked. Logical timeouts
            # and not-found cases are represented by a failed/successful result body.
            status = "success" if fixture.status in {"success", "succeeded"} else (
                fixture.status if fixture.status in {"failed", "blocked"} else "failed"
            )
            return MCPToolResult(tool_name=tool_name, payload=dict(arguments),
                                 status=status, result=dict(fixture.result))
        mismatch_reason = ("tool_undeclared" if tool_name not in self._declared_tools else
                           "arguments_mismatch" if any(item.tool_name == tool_name for item in self._remaining)
                           else "fixture_exhausted")
        return MCPToolResult(
            tool_name=tool_name, payload=dict(arguments), status="failed",
            result={"error_code": "EVAL_FIXTURE_UNMATCHED", "fixture_mismatch_reason": mismatch_reason,
                    "summary": "No declared fixture matched the tool invocation."},
        )
