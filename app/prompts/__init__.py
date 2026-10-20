"""Load the active Agent prompts once per process and render runtime values."""
from importlib.resources import files


def _load_prompt(filename: str) -> str:
    # Package resources are independent of the process working directory.
    text = files(__package__).joinpath(filename).read_text(encoding="utf-8").rstrip("\r\n")
    if not text.strip():
        raise ValueError(f"Prompt resource is empty: {filename}")
    return text


AGENT_SYSTEM_PROMPT = _load_prompt("agent_system.md")
TURN_BUDGET_TEMPLATE = _load_prompt("turn_budget.md")
EXPLORATION_INSTRUCTION = _load_prompt("exploration.md")
FINALIZATION_INSTRUCTION = _load_prompt("finalization.md")


def render_budget_notice(
    *,
    turn: int,
    max_turns: int,
    turn_limit: int,
    no_progress_count: int,
    finalization_reason: str | None,
) -> str:
    heading = TURN_BUDGET_TEMPLATE.format(
        turn=turn,
        max_turns=max_turns,
        turn_limit=turn_limit,
        no_progress_count=no_progress_count,
        finalization_reason=finalization_reason or "exploring",
    )
    instruction = FINALIZATION_INSTRUCTION if finalization_reason is not None else EXPLORATION_INSTRUCTION
    return f"{heading} {instruction}"


# Catch invalid template variables when the module loads, before any model call.
render_budget_notice(turn=1, max_turns=1, turn_limit=1, no_progress_count=0, finalization_reason=None)
