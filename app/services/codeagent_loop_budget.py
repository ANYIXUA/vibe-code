"""根据核验过的工具事实评估进展；恢复时重建，执行时增量更新。"""
from __future__ import annotations

from bisect import bisect_right, insort
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from typing import TypedDict

from app.core.codeagent_limits import MAX_AGENT_TURNS
from app.services.codeagent_evidence import extract_fingerprints, record_evidence_outcome


@dataclass(frozen=True)
class LoopPolicy:
    hard_turns: int
    soft_turns: int
    extension: int
    no_progress_turns: int

    def __post_init__(self) -> None:
        if any(type(getattr(self, item.name)) is not int
               or not 1 <= getattr(self, item.name) <= MAX_AGENT_TURNS for item in fields(self)):
            raise ValueError('Invalid loop policy')

    def tightened_with(self, other: LoopPolicy) -> LoopPolicy:
        """恢复或嵌套策略只能收紧，不得扩大已授予预算。"""
        return LoopPolicy(**{item.name: min(getattr(self, item.name), getattr(other, item.name))
                             for item in fields(self)})


def evidence_fingerprints(observation: Mapping[str, object]) -> set[str]:
    """从受信任注册定义读取证据契约，绝不使用观察中自报的契约或指纹。"""
    from app.services.codeagent_mcp_tools import get_mcp_tool_definition

    definition = get_mcp_tool_definition(str(observation.get('tool_name') or ''))
    return extract_fingerprints(observation, definition.evidence_contract if definition else None)


class LoopStatus(TypedDict):
    turn_limit: int
    hard_turns: int
    no_progress_count: int
    evidence_count: int
    last_progress_turn: int
    finalization_reason: str | None


@dataclass
class LoopProgress:
    """单次执行拥有的增量状态，不可从检查点反序列化或跨任务复用。

    输入观察与决策必须只追加且已有元素不可变；运行时已满足此约束。
    恢复须创建新实例，从账本核验过的事实重新提取，每条观察仅处理一次。
    停滞数为最近一次新证据之后的已完成工具轮次数，同轮多观察只计一次；
    验证器反馈轮不计入，但其消耗的轮次仍受 soft/hard 上限控制。
    """

    extract_evidence: Callable[[Mapping[str, object]], set[str]] | None = field(default=None, repr=False)
    observation_cursor: int = 0
    decision_cursor: int = 0
    seen: set[str] = field(default_factory=set)
    completed_turns: list[int] = field(default_factory=list)
    completed: set[int] = field(default_factory=set)
    call_turns: dict[str, int | None] = field(default_factory=dict)
    last_progress_turn: int = 0
    saved_limit: int = 0

    def update(self, turn: int, observations: Sequence[Mapping[str, object]],
               decisions: Sequence[Mapping[str, object]]) -> None:
        if len(observations) < self.observation_cursor or len(decisions) < self.decision_cursor:
            raise ValueError('LoopProgress requires append-only facts')
        for decision in decisions[self.decision_cursor:]:
            limit = decision.get('turn_limit')
            if type(limit) is int:
                self.saved_limit = max(self.saved_limit, limit)
            observed_turn = decision.get('turn')
            call_id = decision.get('model_tool_call_id')
            if decision.get('action') == 'call_tool' and isinstance(call_id, str) and type(observed_turn) is int:
                if call_id in self.call_turns and self.call_turns[call_id] != observed_turn:
                    self.call_turns[call_id] = None
                else:
                    self.call_turns[call_id] = observed_turn
        self.decision_cursor = len(decisions)
        for observation in observations[self.observation_cursor:]:
            if observation.get('status') in {'waiting_confirmation', 'manual_review', 'in_progress'}:
                continue
            observed_turn = observation.get('turn')
            if observed_turn is None:
                call_id = observation.get('model_tool_call_id')
                observed_turn = self.call_turns.get(call_id) if isinstance(call_id, str) else None
            if type(observed_turn) is not int or not 1 <= observed_turn < turn:
                record_evidence_outcome(str(observation.get('tool_name') or ''), 'missing_turn')
                continue
            evidence = (self.extract_evidence or evidence_fingerprints)(observation)
            if evidence - self.seen:
                self.last_progress_turn = max(self.last_progress_turn, observed_turn)
            self.seen.update(evidence)
            if observed_turn not in self.completed:
                self.completed.add(observed_turn)
                insort(self.completed_turns, observed_turn)
        self.observation_cursor = len(observations)


def assess_turn(policy: LoopPolicy, turn: int, observations: Sequence[Mapping[str, object]],
                decisions: Sequence[Mapping[str, object]], *, progress: LoopProgress | None = None) -> LoopStatus:
    """不传 progress 时从事实重建；运行时传入本次执行实例以避免历史结果重算。"""
    state = progress if progress is not None else LoopProgress()
    state.update(turn, observations, decisions)
    stalled = len(state.completed_turns) - bisect_right(state.completed_turns, state.last_progress_turn)
    limit = min(policy.hard_turns, max(min(policy.soft_turns, policy.hard_turns), state.saved_limit))
    reason = None
    if turn >= policy.hard_turns:
        reason = 'max_turns'
    elif stalled >= policy.no_progress_turns:
        reason = 'no_progress'
    elif turn >= limit:
        if state.last_progress_turn >= turn - policy.extension and state.last_progress_turn > 0:
            limit = min(policy.hard_turns, max(turn + 1, limit + policy.extension))
        else:
            reason = 'soft_turn_limit'
    return {'turn_limit': limit, 'hard_turns': policy.hard_turns,
            'no_progress_count': stalled, 'evidence_count': len(state.seen),
            'last_progress_turn': state.last_progress_turn, 'finalization_reason': reason}
