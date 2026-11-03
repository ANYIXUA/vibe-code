"""工具执行声明协议；声明是待核验输入，不能作为执行事实。"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable, Literal, Mapping

from app.services.codeagent_context import _evidence_refs
from app.services.codeagent_evidence import EVIDENCE_CONTRACTS, extract_fingerprints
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
_TOOL_NAME_BEFORE = re.compile(
    r"(?:通过|调用|执行|使用|运行|(?<!使)用)(?:了|过)?\s*(?:工具\s*)?[`*]*\s*$|"
    r"\b(?:used|called|executed|ran|queried|searched|invoked)\s+(?:the\s+)?(?:tool\s+)?[`*]*\s*$", re.I,
)
_TOOL_NAME_AFTER = re.compile(r"^\s*[`*]*\s*(?:工具|\btool\b)", re.I)
_CODE_ROLE_AFTER = re.compile(r"^\s*[`*]*\s*(?:函数|方法|字段|属性|参数|协议|\b(?:function|method|field|attribute|parameter)\b)", re.I)
_CODE_ROLE_BEFORE = re.compile(r"(?:函数|方法|字段|属性|参数|\b(?:function|method|field|attribute|parameter))\s*[`*]*\s*$", re.I)
_EXPLICIT_NAME = re.compile(
    r"(?:通过|调用|执行|使用|运行|(?<!使)用)(?:了|过)?\s*(?:工具\s*)?[`*]*\s*([a-zA-Z][a-zA-Z0-9_]{0,119})|"
    r"\b(?:used|called|executed|ran|queried|searched|invoked)\s+(?:the\s+)?(?:tool\s+)?[`*]*\s*([a-zA-Z][a-zA-Z0-9_]{0,119})|"
    r"\b([a-zA-Z][a-zA-Z0-9_]{0,119})\s*[`*]*\s*(?:工具|\btool\b)", re.I,
)
# 引文必须紧邻归属语，不能让前一句或转折前的“示例/注入”隐藏真实声明。
_QUOTE_ATTRIBUTION_BEFORE = re.compile(
    r"(?:(?:例如|示例|举例|比如|假设|引用|用户说|用户提到)(?:的)?(?:内容|文本)?(?:为|是|写道|说)?|"
    r"(?:提示)?注入(?:内容|文本|载荷)(?:为|是|写道|说)?|"
    r"\b(?:example|suppose|quoted)(?:\s+(?:text|content))?(?:\s+(?:says|reads|is|was))?|"
    r"\b(?:injection|untrusted)\s+(?:payload|content|text)(?:\s+(?:says|reads|is|was))?)\s*[:：]?\s*$", re.I,
)
_QUOTE_ATTRIBUTION_AFTER = re.compile(
    r"^\s*(?:(?:是|为|属于)(?:一个)?(?:示例|例子|引用|(?:提示)?注入(?:内容|文本|载荷))|"
    r"(?:is|was)\s+(?:an?\s+)?(?:example|quoted text|injection payload)\b)", re.I,
)
_NONASSERTION_BEFORE = re.compile(
    r"(?:尚未|并未|从未|没有|未能|无法|不能|不曾|未|没|准备|计划|打算|建议|可以|需要|应该|应当|将|会|若|如果|如何)"
    r"(?:实际|成功|曾经|真正|再次|先|再|还|尚|暂时|暂|优先|尝试){0,3}"
    r"(?:通过|调用|执行|使用|运行|用|检索|查询)(?:了|过)?\s*[`*]*\s*$|"
    r"\b(?:will|would|could|should|might|may|must|never|not|haven't|hasn't|didn't|cannot|can't|"
    r"plan to|planning to|how to|unable to)\s+"
    r"(?:(?:have|been|successfully|actually|already|really|ever|yet)\s+)*"
    r"(?:use|used|call|called|execute|executed|run|ran|query|queried|search|searched|invoke|invoked)\s+(?:the\s+)?(?:tool\s+)?[`*]*\s*$", re.I,
)
_NONASSERTION_AFTER = re.compile(
    r"^\s*[`*]*\s*(?:工具)?\s*(?:尚未|未能|无法|不能|没有|未|失败|执行失败|调用失败|查询失败|运行失败|将|会|计划|准备|可以|可用于|能够|应该|应当|需要)|"
    r"^\s*[`*]*\s*(?:has |was |is |did )?(?:not |never |unavailable|failed|cannot|could not|will |would |could |should |might |may |can )", re.I,
)
_EXECUTED = re.compile(
    r"通过|使用|调用|执行|运行|(?<!使)用了?|已查|查过|检索了|查询了|"
    r"\b(?:used|called|executed|ran|queried|searched|invoked)\b", re.I,
)
_SUCCEEDED = re.compile(r"成功|已完成|执行完毕|\b(?:successfully|succeeded|completed)\b", re.I)
_FOUND = re.compile(r"发现|查到|找到|查得|确认|证实|检索到|返回了?|查出了?|"
                    r"\b(?:found|find|confirmed|verified|returned|revealed|discovered)\b", re.I)
_EMPTY = re.compile(r"未找到|没有找到|无结果|空结果|未发现|没有发现|\b(?:no matches|no results|nothing|empty)\b", re.I)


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


def detect_tool_claims(answer: str, tool_names: Iterable[str] = ()) -> tuple[DetectedToolClaim, ...]:
    """识别明确工具名的常见中英文断言，不承诺识别所有自然语言改写。"""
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
    visible = "".join(masked)
    names = {name for name in set(EVIDENCE_CONTRACTS) | set(tool_names) | set(_ALIASES) if name}
    registered_names = {name.casefold() for name in names}
    # 执行动词后的英语连接词不是工具名（例如 "is used to" / "is called when"）。
    connectors = {'to', 'when', 'for', 'with', 'by', 'from', 'in', 'on', 'as',
                  'the', 'a', 'an', 'it', 'this', 'that'}
    names.update(name for match in _EXPLICIT_NAME.finditer(visible)
                 if (name := next(group for group in match.groups() if group)).casefold() not in connectors)
    name_pattern = re.compile(
        "|".join(re.escape(name) if name in _ALIASES else r"(?<![a-zA-Z0-9_])" + re.escape(name) + r"(?![a-zA-Z0-9_])"
                 for name in sorted(names, key=len, reverse=True))
        + r"|(?<![a-zA-Z0-9_])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![a-zA-Z0-9_])", re.I,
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
                mentions = list(name_pattern.finditer(clause))
                for index, mention in enumerate(mentions):
                    before = clause[(mentions[index - 1].end() if index else 0):mention.start()]
                    after = clause[mention.end():(mentions[index + 1].start() if index + 1 < len(mentions) else len(clause))]
                    if _NONASSERTION_BEFORE.search(before) or _NONASSERTION_AFTER.search(after):
                        continue
                    if mention.group().casefold() not in registered_names:
                        if (_CODE_ROLE_AFTER.search(after) or _CODE_ROLE_BEFORE.search(before)
                                or not (_TOOL_NAME_BEFORE.search(before) or _TOOL_NAME_AFTER.search(after))):
                            continue
                    local = before + after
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
            if claim.claim_type != "executed" and status not in {"success", "succeeded"}:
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
                contract = definition.evidence_contract if definition else None
                has_result = extract_fingerprints({**observed, "status": "succeeded"}, contract)
                result = observed.get("result")
                not_found = isinstance(result, Mapping) and result.get("status") == "not_found"
                if not has_result or not_found or observed.get("trust") == "blocked":
                    reject("TOOL_CLAIM_RESULT_NOT_VERIFIED", f"nonempty contracted result required: {claim.tool_call_id}")
    actions = ["correct_tool_claims_or_collect_evidence"] if reasons else []
    return reasons, missing, actions
