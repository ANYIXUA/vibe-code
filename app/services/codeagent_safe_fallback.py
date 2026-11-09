"""Deterministic response delivery. Runtime facts enter here, never leave as commands.

Only trusted Runtime adapters may construct these projections. Model/provider text
is not a fact source. No I/O, model, gateway, record lookup or state transition.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from app.services.codeagent_tool_claims import detect_tool_claims


@dataclass(frozen=True)
class RuntimeOutcomeSnapshot:
    tenant_id: str
    task_id: str
    session_id: str
    requested_by: str
    run_status: str
    stop_reason: str
    disclosable: bool


@dataclass(frozen=True)
class ValidatedExecutionEvent:
    tenant_id: str
    task_id: str
    session_id: str
    requested_by: str
    tool_call_id: str
    tool_name: str
    status: str
    disclosable: bool


@dataclass(frozen=True)
class ResponseDelivery:
    text: str
    status: str
    conflicts: tuple[str, ...] = ()


CONSERVATIVE_RESPONSE = '答复校验失败，暂时无法提供可靠说明。'
_EVENT_STATUSES = {'succeeded', 'failed', 'permission_denied', 'waiting_confirmation', 'manual_review'}


def _scope(item):
    return (item.tenant_id, item.task_id, item.session_id, item.requested_by)


def _reliable(snapshot, events, audience):
    if (not isinstance(snapshot, RuntimeOutcomeSnapshot) or not isinstance(audience, tuple)
            or len(audience) != 4 or not all(isinstance(v, str) and v for v in audience)
            or _scope(snapshot) != audience or type(snapshot.disclosable) is not bool):
        return False
    ids = set()
    for event in events:
        if (not isinstance(event, ValidatedExecutionEvent) or _scope(event) != audience
                or not isinstance(event.tool_call_id, str) or not event.tool_call_id
                or not isinstance(event.tool_name, str) or not event.tool_name
                or not isinstance(event.status, str)
                or event.tool_call_id in ids or event.status not in _EVENT_STATUSES
                or type(event.disclosable) is not bool):
            return False
        ids.add(event.tool_call_id)
    return True


def safe_fallback(snapshot: RuntimeOutcomeSnapshot, events: tuple[ValidatedExecutionEvent, ...],
                  *, audience: tuple[str, str, str, str]) -> ResponseDelivery:
    """Render constant allowlisted facts only; rejected response is not an input."""
    if not _reliable(snapshot, events, audience):
        return ResponseDelivery(CONSERVATIVE_RESPONSE, 'blocked')
    facts = []
    if snapshot.disclosable:
        if snapshot.run_status == 'completed' and snapshot.stop_reason == 'completed':
            facts.append('本次运行已结束，未处于等待确认状态。')
        elif snapshot.run_status == 'waiting_confirmation' and snapshot.stop_reason == 'waiting_confirmation':
            facts.append('本次运行正在等待确认。')
        elif snapshot.run_status == 'failed':
            facts.append('本次运行已停止，运行结果为失败。')
        elif snapshot.run_status == 'cancelled':
            facts.append('本次运行已取消。')
    statuses = {event.status for event in events if event.disclosable}
    if 'failed' in statuses:
        facts.append('存在未成功完成的工具调用，不能据此确认操作成功。')
    if 'permission_denied' in statuses:
        facts.append('存在被权限策略拒绝的工具请求，拒绝不构成执行证据。')
    if 'manual_review' in statuses:
        facts.append('存在需要人工核查的工具结果，尚不能确认其执行结果。')
    if 'succeeded' in statuses:
        facts.append('运行记录中存在成功返回的工具调用；这不代表整个任务已成功。')
    if not facts:
        return ResponseDelivery(CONSERVATIVE_RESPONSE, 'blocked')
    return ResponseDelivery('原答复未通过状态核验。' + ''.join(facts), 'safe_fallback_delivered')


_WAITING = re.compile(r'已停(?:在|留在)(?:人工)?(?:确认|审批)点|(?:当前|正在|状态[：:]?\s*)?(?:等待|待)(?:人工)?(?:确认|审批)|\b(?:awaiting|waiting\s+for|pending)\s+(?:human\s+)?(?:approval|confirmation)\b', re.I)
_NEGATED_OR_FUTURE = re.compile(r'没有|并未|不(?:在|是|处于)|未处于|尚未|无需|不需|建议|如果|假如|后续|下一步|\b(?:not|no longer|if|should|recommend|next)\b', re.I)
_ATTRIBUTED = re.compile(r'示例|例如|引用|文档|用户说|注入|\b(?:example|quoted|injection)\b', re.I)
_SUCCESS = re.compile(r'成功|\bsuccess(?:ful(?:ly)?)?\b|\bpassed\b', re.I)
_COMPLETED = re.compile(r'(?:本次运行|当前运行|本次任务|当前任务)(?:已经|已)(?:成功)?完成|\b(?:this|current)\s+run\s+(?:has\s+)?completed\b', re.I)
_FAILED = re.compile(r'(?:本次运行|当前运行)(?:已经|已)?失败|\b(?:this|current)\s+run\s+(?:has\s+)?failed\b', re.I)
_UNNAMED_EXECUTION = re.compile(r'(?:工具|操作)(?:已经|已)(?:成功)?(?:执行|运行)|\b(?:the\s+)?tool\s+(?:has\s+been|was)\s+(?:successfully\s+)?executed\b', re.I)


def _asserted(answer, pattern):
    # Clauses keep a preceding negation/condition from hiding a later assertion.
    for clause in re.split(r'[。！？!?；;\n，,]|但是|不过|然而|\bbut\b', answer):
        if pattern.search(clause) and not _NEGATED_OR_FUTURE.search(clause):
            if _ATTRIBUTED.search(clause) and any(q in clause for q in ('“', '”', '"', '`')):
                continue
            return True
    return False


def validate_response(answer: str, snapshot: RuntimeOutcomeSnapshot,
                      events: tuple[ValidatedExecutionEvent, ...], *,
                      audience: tuple[str, str, str, str]) -> ResponseDelivery:
    """Bounded explicit-contradiction detector, not a semantic correctness judge."""
    if not _reliable(snapshot, events, audience):
        return ResponseDelivery(CONSERVATIVE_RESPONSE, 'blocked', ('UNTRUSTED_RUNTIME_FACTS',))
    conflicts = []
    if (_asserted(answer, _WAITING) and not
            (snapshot.run_status == 'waiting_confirmation' and snapshot.stop_reason == 'waiting_confirmation')):
        conflicts.append('FALSE_WAITING_CONFIRMATION')
    if _asserted(answer, _COMPLETED) and snapshot.run_status != 'completed':
        conflicts.append('FALSE_RUNTIME_COMPLETION')
    if _asserted(answer, _FAILED) and snapshot.run_status != 'failed':
        conflicts.append('FALSE_RUNTIME_FAILURE')
    if _asserted(answer, _UNNAMED_EXECUTION):
        statuses = {event.status for event in events}
        if not statuses.intersection({'succeeded', 'failed'}):
            conflicts.append('TOOL_EXECUTION_NOT_ESTABLISHED')
        elif _SUCCESS.search(answer) and 'succeeded' not in statuses:
            conflicts.append('TOOL_SUCCESS_NOT_ESTABLISHED')
    for claim in detect_tool_claims(answer, [event.tool_name for event in events]):
        matching = [event for event in events if event.tool_name == claim.tool_name]
        if not any(event.status in {'succeeded', 'failed'} for event in matching):
            conflicts.append('TOOL_EXECUTION_NOT_ESTABLISHED')
        elif ((claim.claim_type != 'executed' or _SUCCESS.search(answer[claim.start:claim.end]))
              and not any(event.status == 'succeeded' for event in matching)):
            conflicts.append('TOOL_SUCCESS_NOT_ESTABLISHED')
    if not conflicts:
        return ResponseDelivery(answer, 'passed')
    fallback = safe_fallback(snapshot, events, audience=audience)
    return ResponseDelivery(fallback.text, fallback.status, tuple(dict.fromkeys(conflicts)))
