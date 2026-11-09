"""One-shot deterministic MCP fixtures; no provider or sandbox calls."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.evals.agent_e2e_schema import MCPFixture, _validate_success_result
from app.services.codeagent_mcp_tools import MCPToolResult


@dataclass(frozen=True)
class FixtureUnmatchedRecord:
    """Allowlisted evaluator diagnostics; never retain tool arguments or results."""

    tool_name: str
    mismatch_reason: Literal["tool_undeclared", "arguments_mismatch", "fixture_exhausted"]
    invocation_index: int


class FixtureMCP:
    """Only explicitly declared and not-yet-consumed Observations can be returned."""

    def __init__(self, fixtures: tuple[MCPFixture, ...]) -> None:
        # Directly constructed fixtures must obey the same not_found contract as catalogs.
        for fixture in fixtures:
            if fixture.status == "not_found" or fixture.result.get("status") == "not_found":
                _validate_success_result(fixture.tool_name, fixture.result, "fixture.result", empty=True)
        self._remaining = list(fixtures)
        self._declared_tools = {fixture.tool_name for fixture in fixtures}
        self.invoked_tools: list[str] = []
        self._unmatched_records: list[FixtureUnmatchedRecord] = []

    @property
    def unmatched_records(self) -> tuple[FixtureUnmatchedRecord, ...]:
        return tuple(self._unmatched_records)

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
            # not_found is a completed empty lookup, never a positive finding.
            # Preserve logical outcome in the body across gateway/ledger replay.
            status = "success" if fixture.status in {"success", "succeeded", "not_found"} else (
                fixture.status if fixture.status in {"failed", "blocked"} else "failed"
            )
            result = dict(fixture.result)
            if fixture.status not in {"success", "succeeded"}:
                result["status"] = fixture.status
            return MCPToolResult(tool_name=tool_name, payload=dict(arguments),
                                 status=status, result=result)
        mismatch_reason = ("tool_undeclared" if tool_name not in self._declared_tools else
                           "arguments_mismatch" if any(item.tool_name == tool_name for item in self._remaining)
                           else "fixture_exhausted")
        self._unmatched_records.append(FixtureUnmatchedRecord(
            tool_name=tool_name, mismatch_reason=mismatch_reason,
            invocation_index=len(self.invoked_tools),
        ))
        return MCPToolResult(
            tool_name=tool_name, payload=dict(arguments), status="failed",
            result={"error_code": "EVAL_FIXTURE_UNMATCHED", "fixture_mismatch_reason": mismatch_reason,
                    "summary": "No declared fixture matched the tool invocation."},
        )
