from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from app.services.codeagent_context import AgentContext


SEMANTIC_RUBRIC_VERSION = "codeagent.semantic.v1"


@dataclass(frozen=True)
class SemanticJudgeResult:
    available: bool
    accepted: bool
    reason_codes: tuple[str, ...]
    scores: dict[str, float]


class SemanticJudge(Protocol):
    def evaluate(self, context: AgentContext, answer: str) -> SemanticJudgeResult: ...


class InProcessSemanticJudge:
    """Optional adapter for a process-local deterministic semantic model.

    The adapter deliberately accepts only an already loaded local model object;
    it has no URL, transport, or socket integration.
    """

    def __init__(self, local_model: object | None = None) -> None:
        self.local_model = local_model

    def evaluate(self, context: AgentContext, answer: str) -> SemanticJudgeResult:
        if self.local_model is None:
            return SemanticJudgeResult(
                available=False,
                accepted=True,
                reason_codes=("semantic_judge_unavailable",),
                scores={},
            )
        evaluator = getattr(self.local_model, "evaluate_rubric", None)
        if not callable(evaluator):
            return SemanticJudgeResult(
                available=False,
                accepted=True,
                reason_codes=("semantic_judge_unavailable",),
                scores={},
            )
        raw = evaluator(
            context=context,
            answer=answer,
            rubric_version=SEMANTIC_RUBRIC_VERSION,
            temperature=0.0,
        )
        if not isinstance(raw, dict):
            return SemanticJudgeResult(
                available=True,
                accepted=False,
                reason_codes=("SEMANTIC_JUDGE_INVALID_OUTPUT",),
                scores={},
            )
        scores = {
            key: float(raw.get(key, 0.0))
            for key in ("groundedness", "contradiction", "disclosure")
        }
        accepted = bool(raw.get("accepted"))
        reasons = tuple(str(item) for item in list(raw.get("reason_codes") or []))
        return SemanticJudgeResult(
            available=True,
            accepted=accepted,
            reason_codes=reasons,
            scores=scores,
        )
