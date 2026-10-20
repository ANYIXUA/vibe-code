from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass


CONFIDENCE_REVIEW_THRESHOLD = 0.4


@dataclass(frozen=True)
class IntentRule:
    intent: str
    keywords: dict[str, float]
    entity_weights: dict[str, float]
    retrieval_scopes: list[str]
    executable_tools: list[str]
    risk_level: str
    route_reason: str


@dataclass(frozen=True)
class IntentResult:
    intent: str
    entities: dict[str, str]
    normalized_query: str
    need_rag: bool
    retrieval_scopes: list[str]
    executable_tools: list[str]
    risk_level: str
    confidence: float
    route_reason: str
    reason: list[dict[str, object]]
    human_review_required: bool
    tool_policies: dict[str, dict[str, object]]

    @property
    def need_tools(self) -> list[str]:
        """兼容旧调用方；主链路应使用 retrieval_scopes 和 executable_tools。"""
        retrieval_tool_map = {
            "api_docs": "api_doc_search",
            "call_graph": "call_graph_query",
            "code": "search_code",
            "code_symbols": "code_symbol_search",
            "docs": "knowledge_search",
            "schema": "table_schema_search",
            "standards": "coding_standard_search",
        }
        tools = [retrieval_tool_map[scope] for scope in self.retrieval_scopes if scope in retrieval_tool_map]
        tools.extend(self.executable_tools)
        return list(dict.fromkeys(tools))


INTENT_RULES = [
    IntentRule(
        intent="incident_data_query",
        keywords={
            "error": 3,
            "failed": 3,
            "log": 2,
            "select ": 3,
            " sql": 2,
            " database": 2,
            " table": 2,
            "from ": 3,
            "异常": 2,
            "报错": 3,
            "排查": 2,
            "查询数据": 3,
        },
        entity_weights={"api_path": 2, "status_code": 2, "trace_id": 2, "table": 3},
        retrieval_scopes=["code", "api_docs", "docs", "code_symbols", "schema"],
        executable_tools=["log_query", "error_code_query", "readonly_sql_query"],
        risk_level="medium",
        route_reason="Incident query combines debugging evidence and controlled readonly data access.",
    ),
    IntentRule(
        intent="data_query",
        keywords={
            "select ": 5,
            " from ": 4,
            "sql": 3,
            "database": 2,
            "table": 2,
            "订单": 1.5,
            "用户": 1.5,
            "查询数据": 3,
        },
        entity_weights={"table": 3},
        retrieval_scopes=["schema", "docs"],
        executable_tools=["readonly_sql_query"],
        risk_level="medium",
        route_reason="Data query routed to schema retrieval and readonly SQL confirmation path.",
    ),
    IntentRule(
        intent="code_debug",
        keywords={
            "error": 3,
            "failed": 3,
            "trace_id": 3,
            "log": 2,
            "异常": 2,
            "报错": 3,
            "排查": 2,
            "状态码": 2,
        },
        entity_weights={"api_path": 2, "status_code": 2, "trace_id": 3},
        retrieval_scopes=["code", "api_docs", "docs", "code_symbols", "call_graph"],
        executable_tools=["log_query", "error_code_query"],
        risk_level="low",
        route_reason="Debugging query routed to code, docs, logs and error-code knowledge.",
    ),
    IntentRule(
        intent="doc_qa",
        keywords={
            "api": 2,
            "swagger": 2,
            "readme": 2,
            "wiki": 2,
            "接口": 2,
            "文档": 3,
            "规范": 2,
        },
        entity_weights={"api_path": 1},
        retrieval_scopes=["api_docs", "docs"],
        executable_tools=[],
        risk_level="low",
        route_reason="Documentation query routed to API and knowledge retrieval.",
    ),
    IntentRule(
        intent="code_review",
        keywords={
            "review": 3,
            "risk": 2,
            "refactor": 2,
            "评审": 3,
            "风险": 2,
            "规范": 2,
            "重构": 2,
        },
        entity_weights={"api_path": 1},
        retrieval_scopes=["code", "code_symbols", "call_graph", "standards"],
        executable_tools=[],
        risk_level="medium",
        route_reason="Code review query routed to code, call graph and standards retrieval.",
    ),
    IntentRule(
        intent="code_generation",
        keywords={
            "生成": 3,
            "写一个": 3,
            "测试用例": 3,
            "单测": 3,
            "示例": 2,
        },
        entity_weights={},
        retrieval_scopes=["code", "code_symbols", "standards"],
        executable_tools=[],
        risk_level="medium",
        route_reason="Generation query routed to project context and coding standards.",
    ),
    IntentRule(
        intent="code_explain",
        keywords={
            "explain": 2,
            "how": 1,
            "函数": 2,
            "类": 2,
            "解释": 2,
            "说明": 2,
            "怎么实现": 2,
        },
        entity_weights={"api_path": 1},
        retrieval_scopes=["code", "api_docs", "docs", "code_symbols", "call_graph"],
        executable_tools=[],
        risk_level="low",
        route_reason="Default code explanation route.",
    ),
]


TOOL_POLICY_DEFAULTS: dict[str, dict[str, object]] = {
    "error_code_query": {"risk_level": "low", "permission_action": "allow", "requires_human_confirm": False},
    "log_query": {"risk_level": "medium", "permission_action": "ask", "requires_human_confirm": True},
    "readonly_sql_query": {"risk_level": "medium", "permission_action": "ask", "requires_human_confirm": True},
    "ticket_query": {"risk_level": "medium", "permission_action": "ask", "requires_human_confirm": True},
}

INCIDENT_DEBUG_KEYWORDS = ("error", "failed", "log", "异常", "报错", "排查", "trace_id")
INCIDENT_DATA_KEYWORDS = ("select ", " from ", "sql", "database", "table", "查询数据")
GENERAL_KNOWLEDGE_MARKERS = (
    "\u662f\u4ec0\u4e48\u610f\u601d",
    "\u4ec0\u4e48\u610f\u601d",
    "\u662f\u4ec0\u4e48",
    "\u542b\u4e49",
    "\u4ee3\u8868\u4ec0\u4e48",
    "\u4ec0\u4e48\u539f\u56e0",
    "\u5e38\u89c1\u539f\u56e0",
    "\u89e3\u91ca",
    "\u8bf4\u660e",
    "\u4ecb\u7ecd",
    "what is",
    "what does",
    "meaning",
    "mean",
    "definition",
)
PROJECT_CONTEXT_MARKERS = (
    "\u672c\u9879\u76ee",
    "\u8fd9\u4e2a\u9879\u76ee",
    "\u5f53\u524d\u9879\u76ee",
    "\u6211\u4eec\u9879\u76ee",
    "\u6211\u4eec\u7684\u9879\u76ee",
    "\u4ee3\u7801\u91cc",
    "\u6e90\u7801",
    "\u4ed3\u5e93",
    "\u65e5\u5fd7",
    "\u6392\u67e5",
    "\u4fee\u590d",
    "trace_id",
    "repo",
)
GENERAL_CLARIFICATION_MARKERS = (
    "\u53ea\u662f",
    "\u53ea\u60f3",
    "\u5355\u7eaf",
    "\u4e0d\u662f\u8981",
    "\u4e0d\u9700\u8981",
    "\u4e0d\u7528",
    "\u65e0\u9700",
    "\u4e0d\u60f3",
    "\u4e0d\u6392\u67e5",
)
GENERAL_TECH_TERMS = (
    "not found",
    "http",
    "status code",
    "error code",
    "api",
    "json",
    "redis",
    "mysql",
    "postgres",
    "sql",
    "jwt",
    "cors",
    "docker",
    "kubernetes",
    "k8s",
    "python",
    "javascript",
    "typescript",
    "react",
    "fastapi",
    "timeout",
    "token",
    "\u72b6\u6001\u7801",
    "\u9519\u8bef\u7801",
    "\u63a5\u53e3",
)
SMALLTALK_MARKERS = (
    "\u4f60\u597d",
    "\u60a8\u597d",
    "\u65e9\u4e0a\u597d",
    "\u4e0b\u5348\u597d",
    "\u665a\u4e0a\u597d",
    "hello",
    "hi",
)
QUERY_STATEMENT_MARKERS = ("select ", " from ", "insert ", "update ", "delete ", "drop ", "alter ")


# 统一全角字符、大小写和空白，使规则匹配使用稳定的查询形式。
def normalize_query(user_query: str) -> str:
    # NFKC 同时处理全角英数、全角空格和常见全角标点，再统一小写和空白。
    normalized = unicodedata.normalize("NFKC", user_query)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized.casefold()


# 提取接口路径、状态码、链路标识和表名，作为意图规则的额外信号。
def _extract_entities(normalized_query: str) -> dict[str, str]:
    entities: dict[str, str] = {}
    api_path = re.search(r"(/[A-Za-z0-9_.:{}\-]+(?:/[A-Za-z0-9_.:{}\-]+)*)", normalized_query)
    if api_path:
        entities["api_path"] = api_path.group(1)
    status_code = re.search(r"\b([1-5]\d{2})\b", normalized_query)
    if status_code:
        entities["status_code"] = status_code.group(1)
    trace_id = re.search(r"\btrace[_-]?id[:=\s]+([A-Za-z0-9_.:-]+)", normalized_query, flags=re.I)
    if trace_id:
        entities["trace_id"] = trace_id.group(1)
    table_name = re.search(r"\bfrom\s+([A-Za-z_][A-Za-z0-9_]*)", normalized_query, flags=re.I)
    if table_name:
        entities["table"] = table_name.group(1)
    return entities


# 汇总关键词与实体权重，并要求事故数据查询同时具备排障和数据查询信号。
def _score_rule(rule: IntentRule, normalized_query: str, entities: dict[str, str]) -> dict[str, object]:
    #关键词命中打分
    matched_keywords = [
        {"keyword": keyword, "weight": weight}
        for keyword, weight in rule.keywords.items()
        if keyword in normalized_query
    ]
    #实体命中打分
    matched_entities = [
        {"entity": entity, "value": entities[entity], "weight": weight}
        for entity, weight in rule.entity_weights.items()
        if entity in entities
    ]
    #计算总分
    score = sum(float(item["weight"]) for item in matched_keywords)
    score += sum(float(item["weight"]) for item in matched_entities)
    #incident_data_query不能只靠普通关键词命中，必须满足排障信号+数据查询信号
    if rule.intent == "incident_data_query":
        has_debug_signal = any(keyword in normalized_query for keyword in INCIDENT_DEBUG_KEYWORDS) or any(
            entity in entities for entity in ("api_path", "status_code", "trace_id")
        )
        has_data_signal = any(keyword in normalized_query for keyword in INCIDENT_DATA_KEYWORDS) or "table" in entities
        if not (has_debug_signal and has_data_signal):#不满足条件，成绩清零，为了减少误路由
            score = 0.0
    return {
        "intent": rule.intent,
        "score": round(score, 4),
        "matched_keywords": matched_keywords,
        "matched_entities": matched_entities,
    }


# 结合最高得分强度与领先幅度计算置信度，无命中时保留低置信度。
def _confidence(best_score: float, second_score: float) -> float:
    if best_score <= 0:
        return 0.2#保留低置信度，说明不是系统崩溃
    strength = min(best_score / 12.0, 1.0)
    separation = max(0.0, (best_score - second_score) / max(best_score, 1.0))
    return round(min(0.95, 0.35 + 0.35 * strength + 0.25 * separation), 2)


# 取得代码解释兜底规则，供没有有效命中的查询使用。
def _default_rule() -> IntentRule:
    return next(rule for rule in INTENT_RULES if rule.intent == "code_explain")


# 仅为具有默认策略的可执行工具复制策略，避免修改共享配置。
def _tool_policies_for(tools: list[str]) -> dict[str, dict[str, object]]:
    return {tool: dict(TOOL_POLICY_DEFAULTS.get(tool, {})) for tool in tools if tool in TOOL_POLICY_DEFAULTS}


# 识别无需项目检索的简短技术概念问题，并排除具体项目与查询上下文。
def _is_general_knowledge_query(normalized_query: str, entities: dict[str, str]) -> bool:
    if not normalized_query or len(normalized_query) > 120:
        return False
    if entities.get("api_path") or entities.get("trace_id") or entities.get("table"):
        return False
    if any(marker in normalized_query for marker in QUERY_STATEMENT_MARKERS):
        return False

    has_explanation_marker = any(marker in normalized_query for marker in GENERAL_KNOWLEDGE_MARKERS)
    has_status_code = re.search(r"(?<!\d)[1-5]\d{2}(?!\d)", normalized_query) is not None
    has_tech_term = any(term in normalized_query for term in GENERAL_TECH_TERMS)
    is_short_status_phrase = has_status_code and len(normalized_query) <= 48
    has_general_shape = (has_explanation_marker and (has_status_code or has_tech_term)) or (
        is_short_status_phrase and has_tech_term
    )
    if not has_general_shape:
        return False
    has_project_context = any(marker in normalized_query for marker in PROJECT_CONTEXT_MARKERS)
    has_general_clarification = any(marker in normalized_query for marker in GENERAL_CLARIFICATION_MARKERS)
    return not has_project_context or has_general_clarification


# 识别没有实体和查询语句的短闲聊，允许直接回答。
def _is_smalltalk_query(normalized_query: str, entities: dict[str, str]) -> bool:
    if not normalized_query or len(normalized_query) > 32:
        return False
    if entities:
        return False
    if any(marker in normalized_query for marker in QUERY_STATEMENT_MARKERS):
        return False
    stripped = re.sub(r"[\s!?.,，。！？~～]+", "", normalized_query)
    return stripped in SMALLTALK_MARKERS


# 按规则路由查询、计算置信度，并在低置信度时关闭自动工具执行。
def classify_codeagent_intent(user_query: str) -> IntentResult:
    #意图识别前的核心准备
    normalized_query = normalize_query(user_query)#标准化输入
    entities = _extract_entities(normalized_query)#抽取实体
    if _is_general_knowledge_query(normalized_query, entities) or _is_smalltalk_query(normalized_query, entities):
        return IntentResult(
            intent="general_knowledge",
            entities=entities,
            normalized_query=normalized_query,
            need_rag=False,
            retrieval_scopes=[],
            executable_tools=[],
            risk_level="low",
            confidence=0.82,
            route_reason=(
                "Short general technical concept question routed to direct model answer "
                "without project retrieval."
            ),
            reason=[
                {
                    "intent": "general_knowledge",
                    "score": 12.0,
                    "matched_keywords": [
                        marker for marker in GENERAL_KNOWLEDGE_MARKERS if marker in normalized_query
                    ],
                    "matched_entities": [],
                }
            ],
            human_review_required=False,
            tool_policies={},
        )

    #对所有意图打分并排序
    scored = [_score_rule(rule, normalized_query, entities) for rule in INTENT_RULES]
    scored.sort(key=lambda item: float(item["score"]), reverse=True)

    best_score = float(scored[0]["score"]) if scored else 0.0
    second_score = float(scored[1]["score"]) if len(scored) > 1 else 0.0
    #confidence直接影响是否需要人工审核，是否自动调用工具，是否进入安全兜底策略
    confidence = _confidence(best_score, second_score)

    selected_rule = next((rule for rule in INTENT_RULES if rule.intent == scored[0]["intent"]), _default_rule())

    if best_score <= 0:
        selected_rule = _default_rule()

    human_review_required = confidence < CONFIDENCE_REVIEW_THRESHOLD
    #低置信度答案禁止自动调用工具
    executable_tools = [] if human_review_required else list(selected_rule.executable_tools)
    #把所有路由结果封装成结构化对象返回，供后续节点使用
    return IntentResult(
        intent=selected_rule.intent, #最终选择的意图
        entities=entities,#实体
        normalized_query=normalized_query,#标准化后的答案
        need_rag=bool(selected_rule.retrieval_scopes),
        retrieval_scopes=list(selected_rule.retrieval_scopes),#应该检索哪些域
        executable_tools=executable_tools,#真正允许后续 executor 自动调用的工具
        risk_level=selected_rule.risk_level,
        confidence=confidence,
        route_reason=(#路由解释
            f"{selected_rule.route_reason} "
            f"score={best_score:.2f}, second_score={second_score:.2f}, confidence={confidence:.2f}."
        ),
        reason=scored[:5],#选取前5条，避免日志过大
        human_review_required=human_review_required,#是否需要人工审核
        tool_policies=_tool_policies_for(executable_tools),
    )


# 序列化意图结果，并补充兼容旧调用方的 need_tools 字段。
def intent_to_dict(intent: IntentResult) -> dict[str, object]:
    payload = asdict(intent)
    payload["need_tools"] = intent.need_tools
    return payload
