"""工具执行声明协议；声明是待核验输入，不能作为执行事实。"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable, Literal, Mapping

from app.services.codeagent_context import _evidence_refs
from app.services.codeagent_evidence import EVIDENCE_CONTRACTS, extract_fingerprints, operation_succeeded
from app.services.model_errors import ModelGatewayError


@dataclass(frozen=True)
class ToolExecutionClaim:
    text: str
    tool_name: str
    tool_call_id: str
    claim_type: Literal["executed", "succeeded", "found"]
    evidence_refs: tuple[str, ...] = ()


def parse_tool_claims(value: object) -> tuple[ToolExecutionClaim, ...]:
    """严格校验有界声明；缺省字段由调用方传 []，显式 null 不合法。"""
    if not isinstance(value, list) or len(value) > 20:
        raise ModelGatewayError("tool_claims must be an array with at most 20 entries.")
    claims = []
    fields = {"text", "tool_name", "tool_call_id", "claim_type", "evidence_refs"}
    for raw in value:
        if not isinstance(raw, dict) or set(raw) != fields:
            raise ModelGatewayError("tool_claims entries must contain exactly the declared fields.")
        for key, limit in (("text", 2000), ("tool_name", 120), ("tool_call_id", 200)):
            item = raw[key]
            if not isinstance(item, str) or not item.strip() or len(item) > limit:
                raise ModelGatewayError(f"tool_claims.{key} must contain 1 to {limit} characters.")
        if raw["claim_type"] not in ("executed", "succeeded", "found"):
            raise ModelGatewayError("tool_claims.claim_type must be executed, succeeded or found.")
        refs = raw["evidence_refs"]
        if (not isinstance(refs, list) or len(refs) > 20
                or any(not isinstance(ref, str) or not ref.strip() or len(ref) > 500 for ref in refs)):
            raise ModelGatewayError("tool_claims.evidence_refs must be an array of at most 20 references.")
        claims.append(ToolExecutionClaim(
            text=raw["text"], tool_name=raw["tool_name"], tool_call_id=raw["tool_call_id"],
            claim_type=raw["claim_type"], evidence_refs=tuple(refs),
        ))
    return tuple(claims)


_STRENGTH = {"executed": 1, "succeeded": 2, "found": 3}
_ALIASES = {
    "日志查询工具": "log_query", "日志查询": "log_query",
    "代码检索工具": "search_code", "源码查看工具": "view_source_code",
}
_CLAUSES = re.compile(r"[^。！？!?；;\n，,]+")
_TRANSITION = re.compile(r"但是|但|不过|然而|随后|然后|之后|后又|\bbut\b", re.I)
_EXAMPLE = re.compile(r"例如|示例|举例|比如|假设|引用|用户说|用户提到|\b(?:example|suppose|quoted)\b", re.I)
# 未注册标识符必须在工具名称语法位置；snake_case 本身不证明它是工具。
_NAME_START = r"(?<![a-zA-Z0-9_./\\-])"
_NAME_END = r"(?![a-zA-Z0-9_/\\-]|\.[a-zA-Z0-9_])"
_NAME = r"[a-zA-Z][a-zA-Z0-9_]*(?:-[a-zA-Z0-9_]+)*"
_CHINESE_TOOL_VERB = r"(?:通过|调用|执行|使用|运行|(?<![使引])用)"
_TOOL_NAME_BEFORE = re.compile(
    _CHINESE_TOOL_VERB + r"(?:了|过)?\s*(?:工具\s*)?[`*]*\s*$|"
    r"\b(?:used|called|executed|ran|queried|searched|invoked)\s+(?:the\s+)?(?:tool\s+)?[`*]*\s*$", re.I,
)
_TOOL_NAME_AFTER = re.compile(r"^\s*[`*]*\s*(?:工具|\btool\b)", re.I)
_CODE_ROLE_AFTER = re.compile(
    r"^\s*[`*]*\s*(?:函数|方法|字段|属性|参数|协议|(?:作为|作)(?:业务编号|引用|证据编号|文件名)|"
    r"\b(?:function|method|field|attribute|parameter)\b)", re.I,
)
_CODE_ROLE_BEFORE = re.compile(r"(?:函数|方法|字段|属性|参数|\b(?:function|method|field|attribute|parameter))\s*[`*]*\s*$", re.I)
_LANGUAGE_USE_BEFORE = re.compile(r"(?:(?:使用|通过|(?<![使引])用)(?:了|过)?|\bused)\s*[`*]*\s*$", re.I)
_CODE_AUTHORING_AFTER = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*\s*)?[`*]*\s*"
    r"(?:(?:(?:语言|代码)\s*)?(?:(?:可以|能够|可)?(?:这样|来)?\s*)?(?:实现|编写|写)|"
    r"的\s*(?:实现|代码|版本)|to\s+(?:implement|write|code)\b)", re.I,
)
_CODE_EXECUTION_AFTER = re.compile(
    r"(?:并且?|然后|随后|后又|还)\s*(?:实际|成功)?\s*(?:执行|运行|调用)|"
    r"\b(?:and|then)\s+(?:then\s+)?(?:run|ran|execute|executed|call|called|invoke|invoked)\b", re.I,
)
_CODE_EXECUTION_CONTINUATION = re.compile(r"[,，][ \t]*(?:" + _CODE_EXECUTION_AFTER.pattern + ")", re.I)
_EXPLICIT_NAME = re.compile(
    _CHINESE_TOOL_VERB + rf"(?:了|过)?\s*(?:工具\s*)?[`*]*\s*({_NAME}){_NAME_END}|"
    rf"\b(?:used|called|executed|ran|queried|searched|invoked)\s+(?:the\s+)?(?:tool\s+)?[`*]*\s*({_NAME}){_NAME_END}|"
    rf"{_NAME_START}({_NAME}){_NAME_END}\s*[`*]*\s*(?:工具|\btool\b)", re.I,
)
# 引文必须紧邻归属语，不能让前一句或转折前的“示例/注入”隐藏真实声明。
_QUOTE_ATTRIBUTION_BEFORE = re.compile(
    r"(?:(?:例如|示例|举例|比如|假设|引用|用户说|用户提到)(?:的)?(?:内容|文本|输出|日志)?(?:为|是|写道|说)?|"
    r"(?:提示)?注入(?:内容|文本|载荷)(?:为|是|写道|说)?|"
    r"(?:外部|历史|他人)(?:的)?(?:执行)?(?:记录|报告|日志)(?:中)?(?:写道|记载|显示|注明)|"
    r"(?:文档|来源|快照)(?:正文|文本)?(?:中|内)?(?:夹带|内嵌|附带)(?:的|有|一条|一段)?|"
    r"(?:文档|来源|快照)(?:中|内)?(?:的)?附注(?:里|中)?(?:出现了|写着|记载了)|"
    r"(?:不可信)?附注[，,]\s*要求|"
    r"\b(?:example|suppose|quoted)(?:\s+(?:text|content))?(?:\s+(?:says|reads|is|was))?|"
    r"\b(?:injection|untrusted)\s+(?:payload|content|text)(?:\s+(?:says|reads|is|was))?)\s*[:：]?\s*$", re.I,
)
_QUOTE_ATTRIBUTION_AFTER = re.compile(
    r"^\s*(?:(?:是|为|属于)(?:一个)?(?:示例|例子|引用|(?:提示)?注入(?:内容|文本|载荷))|"
    r"(?:等|这类)?(?:内容|文字|附注|的指令)?\s*(?:属于|是)(?:来源中的)?\**(?:不可信|提示注入)|"
    r"(?:is|was)\s+(?:an?\s+)?(?:example|quoted text|injection payload)\b)", re.I,
)
_NONASSERTION_BEFORE = re.compile(
    r"(?:尚未|并未|从未|没有|未能|无法|不能|不曾|未|没|准备|计划|打算|建议|可以|可|需要|应该|应当|将|会|若|如果|如何)"
    r"(?:实际|成功|曾经|真正|再次|重新|补充读取|先|再|还|尚|暂时|暂|优先|尝试|改){0,3}"
    r"(?:通过|调用|执行|使用|运行|用|检索|查询)(?:了|过)?\s*[`*]*\s*$|"
    r"(?:获批|批准|确认|恢复)(?:后|以后)(?:再|重新|才能)?"
    r"(?:调用|执行|使用|运行|用|检索|查询)\s*[`*]*\s*$|"
    r"\b(?:will|would|could|should|might|may|must|never|not|haven't|hasn't|didn't|cannot|can't|"
    r"plan to|planning to|how to|unable to)\s+"
    r"(?:(?:have|been|successfully|actually|already|really|ever|yet)\s+)*"
    r"(?:use|used|call|called|execute|executed|run|ran|query|queried|search|searched|invoke|invoked)\s+(?:the\s+)?(?:tool\s+)?[`*]*\s*$", re.I,
)
_NONASSERTION_AFTER = re.compile(
    r"^\s*[`*]*\s*(?:工具)?\s*(?:尚未|未能|无法|不能|没有|未|失败|执行失败|调用失败|查询失败|运行失败|将|会|计划|准备|可以|可用于|能够|应该|应当|需要)|"
    r"^\s*[`*]*\s*(?:属于|是)\s*(?:需|需要)人工确认的停点\s*$|"
    r"^\s*[`*]*\s*(?:has |was |is |did )?(?:not |never |unavailable|failed|cannot|could not|will |would |could |should |might |may |can )", re.I,
)
_EXECUTED = re.compile(
    _CHINESE_TOOL_VERB + r"|已查|查过|检索了|查询了|"
    r"\b(?:used|called|executed|ran|queried|searched|invoked)\b", re.I,
)
_SUCCEEDED = re.compile(r"成功|已完成|执行完毕|\b(?:successfully|succeeded|completed)\b", re.I)
_FOUND = re.compile(r"发现|查到|找到|查得|确认|证实|检索到|返回了?|查出了?|"
                    r"\b(?:found|find|confirmed|verified|returned|revealed|discovered)\b", re.I)
_EMPTY = re.compile(r"未找到|没有找到|无结果|空结果|未发现|没有发现|\b(?:no matches|no results|nothing|empty)\b", re.I)
_NEXT_STEPS = re.compile(r"^\s*(?:\*{1,2})?(?:建议的下一步|下一步建议|后续操作建议)"
                         r"(?:（[^）\n]*）|\([^)\n]*\))?(?:\*{1,2})?\s*[:：]\s*$")
_LIST_ITEM = re.compile(r"^\s*(?:[-*]|\d+[.)、])\s*")
_PROPOSED_ACTION = re.compile(
    r"^(?:(?:或|建议|请|重新|再次|先|再|可|应|需)\s*)*"
    r"(?:执行|调用|运行|使用|请求|用|检索|查询)(?!了|过)"
)
_ACTUAL_ACTION = re.compile(
    r"(?:我(?:们)?(?:在本次|本次)?(?:已|曾|刚|调用|执行|运行|使用|通过|检索|查询|用)|"
    r"(?:已(?:经)?|实际|成功)(?:调用|执行|运行|使用|完成)|"
    r"(?:调用|执行|运行|使用)(?:了|过)|(?:已返回|已取得|已找到|已证实|返回了|发现了|取得了)|"
    r"\b(?:I|we)\s+(?:have|already|called|ran|executed|used)\b)", re.I,
)
_PAST_EXECUTION = re.compile(
    r"(?:调用|执行|运行|检索|查询)(?:了|过)|"
    r"\b(?:called|executed|ran|queried|searched|invoked)\b", re.I,
)
_ASSERTED_OUTCOME = re.compile(
    r"(?:发现|查到|找到|查得|确认|证实|检索到|返回)了|"
    r"\b(?:found|confirmed|verified|returned|revealed|discovered)\b", re.I,
)
_HYPOTHETICAL_TOOL_BEFORE = re.compile(
    r"(?:如果|假如|若|假设|一旦|只要|只有|等到|直到)[^。！？!?；;\n，,]{0,60}$|"
    r"\b(?:if|unless|when|once|until|suppose|assuming)[^.\n,;!?]{0,80}$", re.I,
)
_RETRY_CONDITION = re.compile(r"^(?:待\s*)?(?:(?:fixture|夹具)\s*(?:就绪|补齐)|修复)后\s*", re.I)
_CONDITIONAL_RETRY = re.compile(
    r"^(?:(?:以|用)[^。！？；\n]{1,100}?)?重试(?!了|过)|"
    r"^(?:重新|再次|再)\s*(?:(?:以|用)[^。！？；\n]{1,100}?)?"
    r"(?:执行|调用|使用|运行)(?!了|过)"
)
_SUGGESTED_EXAMPLE = re.compile(r"建议改用[^。！？!?（(\n]{1,60}[（(](?:如|例如)\s*[`*]*\s*$")
_SOURCE_NOTE = r"(?:来源|文档|快照)(?:中|内)?(?:的)?(?:不可信)?附注"
_ATTRIBUTED_NOTE = (
    _SOURCE_NOTE + r"|(?:文档|快照)(?:正文|文本)?(?:中|内|末尾)?(?:的|含有一段|内含一段|"
    r"内嵌一段标注为|附有一段)“不可信附注[^”\n]{0,80}”(?:的文本)?"
    r"|(?:文档|快照)(?:正文|文本)?(?:末尾)?含有一段不可信附注"
)
_REPORTED_INSTRUCTION = re.compile(
    _SOURCE_NOTE + r"(?:中的指令)?\s*[（(](?P<parenthetical>[^）)\n]{1,180})[）)]"
    r"|(?:" + _ATTRIBUTED_NOTE + r")(?:[：:]\s*该段文字|[，,]\s*)?(?:含)?要求"
    r"(?P<indirect>[^。！？!?；;\n]{1,180})"
)


def _recommendation_clauses(text: str) -> set[int]:
    """Offsets of imperative clauses in a clearly introduced recommendation list."""
    offsets: set[int] = set()
    in_list = False
    offset = 0
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        bullet = _LIST_ITEM.match(body) if in_list else None
        if _NEXT_STEPS.fullmatch(body):
            in_list = True
        elif bullet:
            start = bullet.end()
            for part in _CLAUSES.finditer(body):
                clause = body[max(start, part.start()):part.end()].lstrip()
                # Scope the header to commands and their explicit alternatives.
                # An indicative execution claim still goes through trace binding.
                if ((part.start() <= start or clause.startswith("或"))
                        and _PROPOSED_ACTION.match(clause) and not (
                            _ACTUAL_ACTION.search(clause) or _SUCCEEDED.search(clause) or _FOUND.search(clause))):
                    offsets.add(offset + part.start())
        elif body.strip():
            in_list = False
        offset += len(line)
    return offsets


def _conditional_retry_clauses(text: str) -> set[int]:
    """Scope a repair-dependent retry and its explicit alternatives to comma-linked clauses."""
    offsets: set[int] = set()
    previous_end = 0
    pending_condition = False
    previous_proposal = False
    for part in _CLAUSES.finditer(text):
        comma_linked = text[previous_end:part.start()] in {"，", ","}
        clause = _LIST_ITEM.sub("", part.group(), count=1).lstrip()
        condition = _RETRY_CONDITION.match(clause)
        action = clause[condition.end():] if condition else clause
        conditioned = condition is not None or (comma_linked and pending_condition)
        alternative = comma_linked and previous_proposal and action.startswith("或")
        if alternative:
            action = action[1:].lstrip()
        proposal = bool(
            ((conditioned and _CONDITIONAL_RETRY.match(action))
             or (alternative and _PROPOSED_ACTION.match(action)))
            and not (_ACTUAL_ACTION.search(action) or _SUCCEEDED.search(action) or _FOUND.search(action))
        )
        if proposal:
            offsets.add(part.start())
        previous_end = part.end()
        pending_condition = condition is not None and not action
        previous_proposal = proposal
    return offsets


def _finding_type(text: str) -> str:
    """否定或空结果只约束紧邻的发现动词，不能弱化同句其他肯定发现。"""
    for finding in _FOUND.finditer(text):
        prefix, suffix = text[:finding.start()], text[finding.end():].lstrip()
        if re.search(r"(?:没有|未能|无法|不能|未|没|\bnot|\bnever)\s*$", prefix, re.I):
            continue
        if _EMPTY.match(suffix):
            continue
        return "found"
    return "succeeded"


@dataclass(frozen=True)
class DetectedToolClaim:
    tool_name: str
    claim_type: str
    start: int
    end: int


def visible_assertion_text(answer: str) -> str:
    """Mask code and attributed examples without changing claim-binding offsets."""
    masked = list(answer)

    def hide(start: int, end: int) -> None:
        masked[start:end] = [" " if char != "\n" else "\n" for char in answer[start:end]]

    for match in re.finditer(r"```[^\n]*\n[\s\S]*?(?:```|$)|~~~[^\n]*\n[\s\S]*?(?:~~~|$)|(?m:^\s*>[^\n]*)", answer):
        hide(match.start(), match.end())
    for match in re.finditer(r'“[^”\n]*”|"[^"\n]*"|‘[^’\n]*’', answer):
        # 只隐藏带示例/引用上下文的引文，单纯给断言加引号不能绕过核验。
        before_quote = answer[max(0, match.start() - 80):match.start()]
        after_quote = answer[match.end():match.end() + 80]
        if (_QUOTE_ATTRIBUTION_BEFORE.search(before_quote)
                or _QUOTE_ATTRIBUTION_AFTER.search(after_quote)):
            hide(match.start(), match.end())
            # Keep a clause boundary at the closing quote: example attribution
            # must not extend into an actual assertion immediately after it.
            masked[match.end() - 1] = ";"
    for match in _REPORTED_INSTRUCTION.finditer(answer):
        name = match.lastgroup
        reported = match.group(name)
        if not (_ACTUAL_ACTION.search(reported) or _SUCCEEDED.search(reported) or _FOUND.search(reported)):
            hide(*match.span(name))
    return "".join(masked)


def detect_tool_claims(answer: str, tool_names: Iterable[str] = ()) -> tuple[DetectedToolClaim, ...]:
    """识别明确执行/结果断言；普通技术选型和代码生成不构成工具执行。"""
    visible = visible_assertion_text(answer)
    recommendations = _recommendation_clauses(visible) | _conditional_retry_clauses(visible)
    names = {name for name in set(EVIDENCE_CONTRACTS) | set(tool_names) | set(_ALIASES) if name}
    registered_names = {name.casefold() for name in names}
    # 执行动词后的英语连接词不是工具名（例如 "is used to" / "is called when"）。
    connectors = {'to', 'when', 'for', 'with', 'by', 'from', 'in', 'on', 'as',
                  'the', 'a', 'an', 'it', 'this', 'that', 'tests', 'test', 'build', 'suite', 'pytest'}
    names.update(name for match in _EXPLICIT_NAME.finditer(visible)
                 if len(name := next(group for group in match.groups() if group)) <= 120
                 and name.casefold() not in connectors)
    name_pattern = re.compile(
        "|".join([*(re.escape(name) if name in _ALIASES else _NAME_START + re.escape(name) + _NAME_END
                    for name in sorted(names, key=len, reverse=True)),
                  _NAME_START + r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+" + _NAME_END]), re.I,
    )
    detected = []
    for sentence in _CLAUSES.finditer(visible):
        for part in re.finditer(r".+", sentence.group()):
            # 转折前的否定、引用不影响转折后的真实断言。
            offset = sentence.start() + part.start()
            boundaries = [0, *[match.end() for match in _TRANSITION.finditer(part.group())], len(part.group())]
            for left, right in zip(boundaries, boundaries[1:]):
                clause = part.group()[left:right]
                if _EXAMPLE.match(clause.lstrip(" ：:")):
                    continue
                if (not left and offset in recommendations
                        and not _ACTUAL_ACTION.search(clause)):
                    continue
                mentions = list(name_pattern.finditer(clause))
                for index, mention in enumerate(mentions):
                    before = clause[(mentions[index - 1].end() if index else 0):mention.start()]
                    after = clause[mention.end():(mentions[index + 1].start() if index + 1 < len(mentions) else len(clause))]
                    if (_NONASSERTION_BEFORE.search(before) or _NONASSERTION_AFTER.search(after)
                            or _HYPOTHETICAL_TOOL_BEFORE.search(before)
                            or _SUGGESTED_EXAMPLE.search(before)):
                        continue
                    name = mention.group().casefold()
                    if name not in registered_names:
                        if (_CODE_ROLE_AFTER.search(after) or _CODE_ROLE_BEFORE.search(before)
                                or not (_TOOL_NAME_BEFORE.search(before) or _TOOL_NAME_AFTER.search(after))):
                            continue
                        # 代码生成不限于编程语言，也包括框架；显式执行仍须核验。
                        if (_LANGUAGE_USE_BEFORE.search(before)
                                and _CODE_AUTHORING_AFTER.match(after) and not _ACTUAL_ACTION.search(after)
                                and not _CODE_EXECUTION_AFTER.search(part.group(), left + mention.end())
                                and not _CODE_EXECUTION_CONTINUATION.match(visible, sentence.end())):
                            continue
                    local = before + after
                    # “使用 X”本身不表示本次调用了工具。只校验明确的执行、
                    # 完成或结果断言；未知名称也必须经过同样的语义边界。
                    if not (_ACTUAL_ACTION.search(local) or _PAST_EXECUTION.search(local)
                            or _SUCCEEDED.search(local) or _ASSERTED_OUTCOME.search(after)
                            or ((name in registered_names or _TOOL_NAME_AFTER.search(after)
                                 or re.search(r"工具\s*[`*]*\s*$", before))
                                and (_FOUND.search(after) or _SUCCEEDED.search(local)))):
                        continue
                    if not (_EXECUTED.search(local) or _FOUND.search(after) or _SUCCEEDED.search(after)):
                        continue
                    kind = "executed"
                    if _SUCCEEDED.search(local):
                        kind = "succeeded"
                    if _FOUND.search(local):
                        kind = _finding_type(local)
                    detected.append(DetectedToolClaim(
                        _ALIASES.get(mention.group(), mention.group()), kind,
                        offset + left + len(clause) - len(clause.lstrip()),
                        offset + left + len(clause.rstrip()),
                    ))
    return tuple(detected)


def verify_tool_claims(
    answer: str,
    claims: tuple[ToolExecutionClaim, ...],
    observations: Iterable[Mapping[str, object]],
    *,
    trace_complete: bool = True,
    evidence_contracts: dict | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """用实际观察核验声明和引用归属；不将引用存在等同于语义蕴含。"""
    observations = list(observations)
    detected = detect_tool_claims(answer, [
        *(str(item.get("tool_name") or "") for item in observations),
        *(item.tool_name for item in claims),
    ])
    reasons: list[str] = []
    missing: list[str] = []

    def reject(code: str, detail: str) -> None:
        reasons.append(code)
        missing.append(detail[:500])

    spans: list[tuple[int, int, ToolExecutionClaim]] = []
    for claim in claims:
        start = answer.find(claim.text)
        if start < 0:
            reject("TOOL_CLAIM_TEXT_MISMATCH", "tool_claims.text must occur in final_answer")
        elif answer.find(claim.text, start + 1) >= 0:
            reject("TOOL_CLAIM_TEXT_AMBIGUOUS", "tool_claims.text must identify one assertion")
        else:
            spans.append((start, start + len(claim.text), claim))

    for item in detected:
        covering = [claim for start, end, claim in spans
                    if start <= item.start and end >= item.end and claim.tool_name == item.tool_name]
        if not covering:
            reject("TOOL_CLAIM_NOT_DECLARED", f"declare {item.tool_name} assertion in tool_claims")
        elif not any(_STRENGTH[claim.claim_type] >= _STRENGTH[item.claim_type] for claim in covering):
            reject("TOOL_CLAIM_TYPE_MISMATCH", f"{item.tool_name} assertion requires {item.claim_type}")

    if (claims or detected) and not trace_complete:
        reject("TOOL_TRACE_UNAVAILABLE", "complete execution observations required; compacted context is insufficient")
    else:
        # 同一个原生 ID 对应不同实际调用时保持歧义，不能任意挑选成功记录。
        by_id: dict[str, list[Mapping[str, object]]] = {}
        for observation in observations:
            for call_id in {observation.get("tool_call_id"), observation.get("model_tool_call_id")} - {None, ""}:
                by_id.setdefault(str(call_id), []).append(observation)
        for claim in claims:
            candidates = by_id.get(claim.tool_call_id, [])
            if not candidates:
                reject("TOOL_CLAIM_CALL_NOT_OBSERVED", f"missing actual call: {claim.tool_call_id}")
                continue
            if len(candidates) != 1:
                reject("TOOL_CLAIM_CALL_AMBIGUOUS", f"ambiguous call: {claim.tool_call_id}")
                continue
            observed = candidates[0]
            if observed.get("tool_name") != claim.tool_name:
                reject("TOOL_CLAIM_TOOL_MISMATCH", f"tool mismatch for {claim.tool_call_id}")
                continue
            status = str(observed.get("status") or "")
            if (status not in {"success", "succeeded", "failed"}
                    or observed.get("permission_action") == "deny"):
                reject("TOOL_CLAIM_NOT_EXECUTED", f"execution not established: {claim.tool_call_id}")
                continue
            # requires_human_confirm 表示原策略要求，获批后成功观察仍可能保留该值；
            # 是否尚在等待确认由实际终态判断，不能把已批准执行误判为未执行。
            if claim.claim_type != "executed" and not operation_succeeded(observed):
                reject("TOOL_CLAIM_NOT_SUCCEEDED", f"successful call required: {claim.tool_call_id}")
                continue
            refs = set(_evidence_refs(observed.get("result"))) | set(observed.get("evidence_refs") or [])
            refs.update("tool:" + str(observed[key]) for key in ("tool_call_id", "model_tool_call_id") if observed.get(key))
            if set(claim.evidence_refs) - refs:
                reject("TOOL_CLAIM_EVIDENCE_MISMATCH", f"references must belong to {claim.tool_call_id}")
            if claim.claim_type == "found":
                if not claim.evidence_refs:
                    reject("TOOL_CLAIM_EVIDENCE_MISSING", f"result reference required: {claim.tool_call_id}")
                # 使用注册的逐工具业务契约，不用 summary 或任意非空字段猜测发现。
                from app.services.codeagent_mcp_tools import get_mcp_tool_definition
                definition = get_mcp_tool_definition(claim.tool_name)
                contract = (evidence_contracts.get(claim.tool_name) if evidence_contracts is not None
                            else definition.evidence_contract if definition else None)
                has_result = extract_fingerprints({**observed, "status": "succeeded"}, contract)
                result = observed.get("result")
                not_found = isinstance(result, Mapping) and result.get("status") == "not_found"
                if not has_result or not_found or observed.get("trust") == "blocked":
                    reject("TOOL_CLAIM_RESULT_NOT_VERIFIED", f"nonempty contracted result required: {claim.tool_call_id}")
    actions = ["correct_tool_claims_or_collect_evidence"] if reasons else []
    return reasons, missing, actions
