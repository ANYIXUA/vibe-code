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
    # 约定按任务上下文和最终答案返回语义验收结果的接口。
    def evaluate(self, context: AgentContext, answer: str) -> SemanticJudgeResult: ...


class InProcessSemanticJudge:
    """当前进程内确定性语义模型的可选适配器。

    只接受已经加载的本地模型对象，不接入 URL、传输层或套接字。
    """

    # 保存已经加载到当前进程的可选语义模型对象。
    def __init__(self, local_model: object | None = None) -> None:
        self.local_model = local_model

    # 调用本地模型的固定量表，校验返回结构并整理接受状态、原因和评分。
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
