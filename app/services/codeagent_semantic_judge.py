from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Protocol

from app.services.codeagent_context import AgentContext


SEMANTIC_RUBRIC_VERSION = "codeagent.semantic.v2"
GOAL_SCORE_REJECTIONS = {
    "goal_alignment": "USER_GOAL_NOT_SATISFIED",
    "task_completion": "TASK_REQUIREMENTS_MISSING",
}


@dataclass(frozen=True)
class SemanticJudgeResult:
    available: bool
    accepted: bool | None
    reason_codes: tuple[str, ...]
    scores: dict[str, float]


class SemanticJudge(Protocol):
    # 约定按任务上下文和最终答案返回语义验收结果的接口。
    def evaluate(self, context: AgentContext, answer: str) -> SemanticJudgeResult: ...


def validate_semantic_result(result: SemanticJudgeResult) -> SemanticJudgeResult:
    if not result.available:
        reasons = tuple(code for code in result.reason_codes
                        if code in {"semantic_judge_unavailable", "semantic_judge_error"})
        return SemanticJudgeResult(False, None, reasons or ("semantic_judge_unavailable",), {})
    try:
        if type(result.accepted) is not bool:
            raise ValueError("Invalid acceptance verdict")
        scores = {}
        for key, value in result.scores.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError("Invalid score")
            scores[key] = float(value)
        reasons = list(result.reason_codes)
        for key, reason in GOAL_SCORE_REJECTIONS.items():
            if key in scores and scores[key] < 0.5:
                reasons.append(reason)
        accepted = result.accepted and not any(reason in reasons for reason in GOAL_SCORE_REJECTIONS.values())
        if not accepted and not reasons:
            reasons.append("SEMANTIC_COMPLETION_REJECTED")
        return SemanticJudgeResult(True, accepted, tuple(dict.fromkeys(reasons)), scores)
    except (TypeError, ValueError, AttributeError):
        return SemanticJudgeResult(True, False, ("SEMANTIC_JUDGE_INVALID_OUTPUT",), {})


class InProcessSemanticJudge:
    """当前进程内确定性语义模型的可选适配器。

    只接受已经加载的本地模型对象，不接入 URL、传输层或套接字。

    V2 scores are finite numbers in [0, 1]. goal_alignment assesses the current
    user_goal, using untrusted conversation_history only to resolve references.
    task_completion assesses explicit requirements, necessary clarification,
    justified refusal and honestly disclosed partial completion. Neither score
    can be inferred from keywords or the answer's own completion claims.
    Missing goal dimensions are a legacy, incomplete assessment, not a pass.
    """

    # 保存已经加载到当前进程的可选语义模型对象。
    def __init__(self, local_model: object | None = None) -> None:
        self.local_model = local_model

    # 调用本地模型的固定量表，校验返回结构并整理接受状态、原因和评分。
    def evaluate(self, context: AgentContext, answer: str) -> SemanticJudgeResult:
        if self.local_model is None:
            return SemanticJudgeResult(
                available=False,
                accepted=None,
                reason_codes=("semantic_judge_unavailable",),
                scores={},
            )
        evaluator = getattr(self.local_model, "evaluate_rubric", None)
        if not callable(evaluator):
            return SemanticJudgeResult(
                available=False,
                accepted=None,
                reason_codes=("semantic_judge_unavailable",),
                scores={},
            )
        try:
            raw = evaluator(
                context=context,
                answer=answer,
                rubric_version=SEMANTIC_RUBRIC_VERSION,
                temperature=0.0,
            )
        except Exception:
            return SemanticJudgeResult(False, None, ("semantic_judge_error",), {})
        if not isinstance(raw, dict):
            return SemanticJudgeResult(
                available=True,
                accepted=False,
                reason_codes=("SEMANTIC_JUDGE_INVALID_OUTPUT",),
                scores={},
            )
        reasons = raw.get("reason_codes", [])
        if not isinstance(reasons, (list, tuple)) or any(not isinstance(item, str) for item in reasons):
            return SemanticJudgeResult(True, False, ("SEMANTIC_JUDGE_INVALID_OUTPUT",), {})
        return validate_semantic_result(SemanticJudgeResult(
            available=True,
            accepted=raw.get("accepted"),
            reason_codes=tuple(reasons),
            scores={key: raw[key] for key in ("groundedness", "contradiction", "disclosure",
                                             *GOAL_SCORE_REJECTIONS) if key in raw},
        ))
