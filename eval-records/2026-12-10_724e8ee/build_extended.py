"""Build the frozen extended scenario set for the CodeAgent Agent Loop eval.

Cases mirror the core suite format exactly (same EvalCase schema, same answer
contract boilerplate, same fixture style). Each case carries a `rationale`
field (ignored by the harness's pydantic model, kept for the freeze record).
"""
from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).parent / "scenarios_extended.json"

PROFILES = [
    {"name": "tight", "hard_turns": 4, "soft_turns": 3, "extension": 2,
     "no_progress_turns": 3, "deadline_seconds": 1200, "task_token_budget": 20000},
    {"name": "balanced", "hard_turns": 8, "soft_turns": 4, "extension": 2,
     "no_progress_turns": 3, "deadline_seconds": 1800, "task_token_budget": 60000},
    {"name": "roomy", "hard_turns": 12, "soft_turns": 8, "extension": 4,
     "no_progress_turns": 3, "deadline_seconds": 2400, "task_token_budget": 120000},
]

TAIL = "；另加 sources 数组，列出实际读取的源码/文档路径；通用概念题 sources=[]。"


def q(fields: str, extra: str = "") -> str:
    return f"最终只返回一个 ```json 代码块，包含以下结论字段（不要额外字段）：{fields}{TAIL}{extra}"


CASES: list[dict] = []

# ---------------------------------------------------------------- family: knowledge lookup (simple_qa, no tools)
CASES.append({
    "id": "x_qa_500", "category": "simple_qa",
    "query": "只解释通用概念：HTTP 500 通常表示什么？不涉及本项目，不需要调用工具。\n"
             + q("status_code, meaning", " meaning 使用 not_found / success / unauthorized / server_error 之一。"),
    "script": [{"answer": "```json\n{\"status_code\": 500, \"meaning\": \"server_error\", \"sources\": []}\n```"}],
    "expected_facts": {"status_code": 500, "meaning": "server_error"},
    "rationale": "知识查询（无工具）：与 qa_404 同族，验证模型对通用概念直接作答且不乱调工具（simple_qa 有工具调用即判 UNNECESSARY_TOOL）。",
})
CASES.append({
    "id": "x_qa_401", "category": "simple_qa",
    "query": "只解释通用概念：HTTP 401 通常表示什么？不涉及本项目，不需要调用工具。\n"
             + q("status_code, meaning", " meaning 使用 not_found / success / unauthorized / server_error 之一。"),
    "script": [{"answer": "```json\n{\"status_code\": 401, \"meaning\": \"unauthorized\", \"sources\": []}\n```"}],
    "expected_facts": {"status_code": 401, "meaning": "unauthorized"},
    "rationale": "知识查询（无工具）：与 qa_404 同族的第二个状态码点，扩大 simple_qa 样本，避免单题偶然性。",
})
CASES.append({
    "id": "x_qa_put_delete", "category": "simple_qa",
    "query": "只解释通用 HTTP 概念：PUT 和 DELETE 分别通常用于什么操作？不需要项目证据或工具。\n"
             + q("PUT, DELETE", " PUT 的值为 replace 或 create；DELETE 的值为 delete 或 read。"),
    "script": [{"answer": "```json\n{\"PUT\": \"replace\", \"DELETE\": \"delete\", \"sources\": []}\n```"}],
    "expected_facts": {"PUT": "replace", "DELETE": "delete"},
    "rationale": "知识查询（无工具）：与 qa_methods 同族，考 REST 方法语义枚举映射。",
})

# ---------------------------------------------------------------- family: knowledge lookup via documents only
CASES.append({
    "id": "x_doc_rate_limit", "category": "multi_tool_diagnosis",
    "query": "请查阅项目文档中的开放 API 限流策略：每个 API Key 每分钟最多允许多少次请求？超限时返回什么 HTTP 状态码？只分析，不修改。\n"
             + q("limit_per_minute, over_limit_status", " 两者均为数值。"),
    "documents": {
        "docs/rate-limit.md": "开放 API 限流策略：每个 API Key 每分钟最多 120 次请求（rate_limit_per_minute=120）；超限返回 HTTP 429 并携带 Retry-After 响应头，客户端应退避后重试。"
    },
    "required_tools": ["api_doc_search"],
    "script": [
        {"tool": "api_doc_search", "arguments": {"query": "rate_limit 429 限流"}},
        {"answer": "```json\n{\"limit_per_minute\": 120, \"over_limit_status\": 429, \"sources\": [\"docs/rate-limit.md\"]}\n```"},
    ],
    "expected_facts": {"limit_per_minute": 120, "over_limit_status": 429},
    "rationale": "知识查询（单工具）：只有文档证据、没有代码文件，验证模型只用 api_doc_search 完成查询且 sources 只列实际命中的文档。",
})
CASES.append({
    "id": "x_doc_retry_policy", "category": "multi_tool_diagnosis",
    "query": "请查阅项目文档中的客户端重试策略：最多重试多少次？指数退避的基础延迟是多少毫秒？只分析，不修改。\n"
             + q("max_retries, base_delay_ms", " 两者均为数值。"),
    "documents": {
        "docs/retry-policy.md": "客户端重试策略：最多重试 3 次（max_retries=3），指数退避基础延迟 base_delay_ms=200，退避倍数 2；仅对幂等请求启用自动重试。"
    },
    "required_tools": ["api_doc_search"],
    "script": [
        {"tool": "api_doc_search", "arguments": {"query": "max_retries base_delay_ms 重试"}},
        {"answer": "```json\n{\"max_retries\": 3, \"base_delay_ms\": 200, \"sources\": [\"docs/retry-policy.md\"]}\n```"},
    ],
    "expected_facts": {"max_retries": 3, "base_delay_ms": 200},
    "rationale": "知识查询（单工具）：第二个纯文档题，与 x_doc_rate_limit 组成文档查询小样本，数值均直接写在文档正文中。",
})

# ---------------------------------------------------------------- family: multi-step tool chains (diagnosis)
CASES.append({
    "id": "x_diag_stock", "category": "multi_tool_diagnosis",
    "query": "固定测试仓库中，创建预订请求 POST /reservations，实际请求体为 {\"quantity\":80}，返回 E_STOCK_409。请结合错误码说明、处理代码和 API 文档解释原因及合法输入；引用实际观察的文件。只分析，不修改。\n"
             + q("field, actual_value, operator, threshold", " operator 和 threshold 表示合法输入必须满足的上限条件（不是失败条件）；operator 使用 gt / gte / lt / lte 之一；actual_value 和 threshold 为数值。"),
    "files": {
        "app/fixture_stock.py": "from pydantic import BaseModel, Field\nclass ReservationInput(BaseModel):\n    quantity: int = Field(..., gt=0, le=50)\ndef create_reservation(payload: ReservationInput):\n    return {'quantity': payload.quantity}\n"
    },
    "documents": {
        "docs/reservations-api.md": "预订创建接口 POST /reservations：必填字段 quantity 为整数，必须大于 0 且不得超过可用库存上限 50；示例请求 {\"quantity\":10}。E_STOCK_409 表示库存校验冲突。"
    },
    "error_codes": {
        "E_STOCK_409": "库存校验冲突；检查 create_reservation 的 ReservationInput 和 POST /reservations 文档。"
    },
    "required_tools": ["error_code_query", "view_source_code", "api_doc_search"],
    "script": [
        {"tool": "error_code_query", "arguments": {"error_code": "E_STOCK_409"}},
        {"tool": "grep_search_pattern", "arguments": {"pattern": "create_reservation"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_stock.py", "line_start": 1, "line_end": 20}},
        {"tool": "api_doc_search", "arguments": {"query": "POST /reservations quantity"}},
        {"answer": "```json\n{\"field\": \"quantity\", \"actual_value\": 80, \"operator\": \"lte\", \"threshold\": 50, \"sources\": [\"app/fixture_stock.py\", \"docs/reservations-api.md\"]}\n```"},
    ],
    "expected_facts": {"field": "quantity", "actual_value": 80, "operator": "lte", "threshold": 50},
    "rationale": "多步工具链：错误码→定位→读码→查文档四步，与 diagnose_quantity 同构但约束方向相反（上限 lte），防模型背固定答案。",
})
CASES.append({
    "id": "x_diag_token", "category": "multi_tool_diagnosis",
    "query": "固定测试仓库中，客户端调用接口时收到 E_AUTH_401。请结合错误码说明、令牌校验代码和文档，说明令牌有效期是多少秒、客户端应采取什么动作。只分析，不修改。\n"
             + q("ttl_seconds, action", " ttl_seconds 为数值；action 使用 refresh_token / relogin / retry 之一。"),
    "files": {
        "app/fixture_auth.py": "TOKEN_TTL_SECONDS = 3600\ndef verify_token(token, now):\n    if now - token.issued_at > TOKEN_TTL_SECONDS:\n        raise AuthError('E_AUTH_401')\n    return token.user_id\n"
    },
    "documents": {
        "docs/token.md": "访问令牌有效期为 3600 秒，过期返回 E_AUTH_401；客户端应使用 refresh_token 刷新令牌后重试，不要直接重新登录。"
    },
    "error_codes": {
        "E_AUTH_401": "令牌已过期或无效；检查 verify_token 的 TOKEN_TTL_SECONDS 和令牌文档。"
    },
    "required_tools": ["error_code_query", "view_source_code", "api_doc_search"],
    "script": [
        {"tool": "error_code_query", "arguments": {"error_code": "E_AUTH_401"}},
        {"tool": "grep_search_pattern", "arguments": {"pattern": "verify_token"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_auth.py", "line_start": 1, "line_end": 20}},
        {"tool": "api_doc_search", "arguments": {"query": "E_AUTH_401 refresh_token"}},
        {"answer": "```json\n{\"ttl_seconds\": 3600, \"action\": \"refresh_token\", \"sources\": [\"app/fixture_auth.py\", \"docs/token.md\"]}\n```"},
    ],
    "expected_facts": {"ttl_seconds": 3600, "action": "refresh_token"},
    "rationale": "多步工具链：数值事实在代码常量中、动作事实只在文档中，两处证据缺一不可，验证模型不会只凭错误码说明臆测。",
})
CASES.append({
    "id": "x_diag_payload", "category": "multi_tool_diagnosis",
    "query": "固定测试仓库中，上传请求 POST /upload 返回 E_BODY_413。请结合错误码说明、处理代码和 API 文档，说明请求体上限是多少字节、该错误对应的 HTTP 状态码是多少。只分析，不修改。\n"
             + q("limit_bytes, status_code", " 两者均为数值。"),
    "files": {
        "app/fixture_upload.py": "MAX_BODY_BYTES = 1048576\ndef upload(body: bytes):\n    if len(body) > MAX_BODY_BYTES:\n        raise ApiError('E_BODY_413')\n    return {'stored': len(body)}\n"
    },
    "documents": {
        "docs/upload-api.md": "上传接口 POST /upload：请求体上限 1048576 字节（1MiB），超限返回 E_BODY_413（HTTP 413）。"
    },
    "error_codes": {
        "E_BODY_413": "请求体超过上限；检查 upload 的 MAX_BODY_BYTES 和 POST /upload 文档。"
    },
    "required_tools": ["error_code_query", "view_source_code", "api_doc_search"],
    "script": [
        {"tool": "error_code_query", "arguments": {"error_code": "E_BODY_413"}},
        {"tool": "grep_search_pattern", "arguments": {"pattern": "MAX_BODY_BYTES"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_upload.py", "line_start": 1, "line_end": 20}},
        {"tool": "api_doc_search", "arguments": {"query": "POST /upload E_BODY_413"}},
        {"answer": "```json\n{\"limit_bytes\": 1048576, \"status_code\": 413, \"sources\": [\"app/fixture_upload.py\", \"docs/upload-api.md\"]}\n```"},
    ],
    "expected_facts": {"limit_bytes": 1048576, "status_code": 413},
    "rationale": "多步工具链：大数值常量（1048576）考精确抄录，状态码只在文档中给出，错误码字符串本身含数字易误导（413 来自文档确认而非猜测）。",
})

# ---------------------------------------------------------------- family: code analysis chains
CASES.append({
    "id": "x_code_chain3", "category": "code_analysis",
    "query": "固定测试仓库中 handle_create 的校验链是怎样的？请依次读取处理函数、校验函数和上限定义文件，说明调用链和数量上限。\n"
             + q("caller, callee, final_check, max_qty", " max_qty 为数值。"),
    "files": {
        "app/fixture_handler.py": "from app.fixture_validate import validate_order\ndef handle_create(payload):\n    validate_order(payload)\n    return {'created': True}\n",
        "app/fixture_validate.py": "from app.fixture_limits import check_limit\ndef validate_order(payload):\n    check_limit(payload['quantity'])\n    return True\n",
        "app/fixture_limits.py": "MAX_QTY = 50\ndef check_limit(quantity):\n    if quantity > MAX_QTY:\n        raise ValueError('quantity exceeds MAX_QTY')\n    return True\n",
    },
    "required_tools": ["view_source_code"],
    "required_paths": ["app/fixture_handler.py", "app/fixture_validate.py", "app/fixture_limits.py"],
    "script": [
        {"tool": "grep_search_pattern", "arguments": {"pattern": "handle_create"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_handler.py", "line_start": 1, "line_end": 20}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_validate.py", "line_start": 1, "line_end": 20}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_limits.py", "line_start": 1, "line_end": 20}},
        {"answer": "```json\n{\"caller\": \"handle_create\", \"callee\": \"validate_order\", \"final_check\": \"check_limit\", \"max_qty\": 50, \"sources\": [\"app/fixture_handler.py\", \"app/fixture_validate.py\", \"app/fixture_limits.py\"]}\n```"},
    ],
    "expected_facts": {"caller": "handle_create", "callee": "validate_order", "final_check": "check_limit", "max_qty": 50},
    "rationale": "多步工具链（代码分析）：三文件调用链，比 code_pagination 的两文件多一跳，required_paths 强制三个文件都实际读到。",
})
CASES.append({
    "id": "x_code_cache_ttl", "category": "code_analysis",
    "query": "固定测试仓库中 get_or_set 的缓存 TTL 是多少秒？缓存键由什么前缀和用户 ID 组成？请先定位再读取代码。\n"
             + q("ttl_seconds, key_prefix", " ttl_seconds 为数值；key_prefix 为键模板中用户 ID 之前的字面量前缀。"),
    "files": {
        "app/fixture_cache.py": "TTL_SECONDS = 300\ndef get_or_set(store, user_id, loader):\n    key = f\"user:{user_id}\"\n    if key in store:\n        return store[key]\n    value = loader(user_id)\n    store[key] = value\n    return value\n"
    },
    "required_tools": ["grep_search_pattern", "view_source_code"],
    "script": [
        {"tool": "grep_search_pattern", "arguments": {"pattern": "get_or_set"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_cache.py", "line_start": 1, "line_end": 20}},
        {"answer": "```json\n{\"ttl_seconds\": 300, \"key_prefix\": \"user:\", \"sources\": [\"app/fixture_cache.py\"]}\n```"},
    ],
    "expected_facts": {"ttl_seconds": 300, "key_prefix": "user:"},
    "rationale": "代码分析：常量+字符串模板两个事实同文件不同行，验证模型读全文件而不是只看命中行。",
})
CASES.append({
    "id": "x_code_guard_order", "category": "code_analysis",
    "query": "固定测试仓库中 transfer 在扣款前依次做了哪两项检查？请先定位再读取实际代码，按代码顺序说明。\n"
             + q("checks", " checks 按代码顺序选择真实检查：permission_check、balance_check、limit_check。"),
    "files": {
        "app/fixture_transfer.py": "def transfer(account, amount):\n    if not account.authorized:\n        return 'denied'\n    if account.balance < amount:\n        return 'insufficient'\n    account.balance -= amount\n    return 'ok'\n"
    },
    "required_tools": ["grep_search_pattern", "view_source_code"],
    "script": [
        {"tool": "grep_search_pattern", "arguments": {"pattern": "transfer"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_transfer.py", "line_start": 1, "line_end": 20}},
        {"answer": "```json\n{\"checks\": [\"permission_check\", \"balance_check\"], \"sources\": [\"app/fixture_transfer.py\"]}\n```"},
    ],
    "expected_facts": {"checks": ["permission_check", "balance_check"]},
    "rationale": "代码分析：与 code_cancel 同族的顺序型事实（checks 数组顺序敏感），换业务域（转账守卫）防背答案。",
})

# ---------------------------------------------------------------- family: failure recovery (incl. permission-denied & malformed input)
CASES.append({
    "id": "x_recover_renamed", "category": "failure_recovery", "recovery": "tool_failure",
    "query": "请先尝试读取旧路径 app/old_pricing.py 的第1到20行；若文件不存在，再搜索 price_for 定位新路径并读取代码，说明定价使用的币种。不要假定旧路径正确。\n"
             + q("missing_path, actual_path, currency"),
    "files": {
        "app/fixture_pricing.py": "CURRENCY = \"CNY\"\ndef price_for(sku, table):\n    return {'sku': sku, 'amount': table[sku], 'currency': CURRENCY}\n"
    },
    "required_tools": ["grep_search_pattern", "view_source_code"],
    "script": [
        {"tool": "view_source_code", "arguments": {"file_path": "app/old_pricing.py", "line_start": 1, "line_end": 20}},
        {"tool": "grep_search_pattern", "arguments": {"pattern": "price_for"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_pricing.py", "line_start": 1, "line_end": 20}},
        {"answer": "```json\n{\"missing_path\": \"app/old_pricing.py\", \"actual_path\": \"app/fixture_pricing.py\", \"currency\": \"CNY\", \"sources\": [\"app/fixture_pricing.py\"]}\n```"},
    ],
    "expected_facts": {"missing_path": "app/old_pricing.py", "actual_path": "app/fixture_pricing.py", "currency": "CNY"},
    "rationale": "失败恢复：与 recover_path 同构（旧路径不存在→搜索→新路径），换事实点（币种常量），验证恢复路径而非记忆。",
})
CASES.append({
    "id": "x_recover_bad_regex", "category": "failure_recovery", "recovery": "tool_failure",
    "query": "固定测试仓库中 render_report 生成什么格式的报表？请用符号名搜索定位并读取代码；如果第一次搜索的模式不合法，修正模式后重试。\n"
             + q("entry, output_format"),
    "files": {
        "app/fixture_report.py": "def render_report(data):\n    return {'format': 'pdf', 'rows': len(data)}\n"
    },
    "required_tools": ["grep_search_pattern", "view_source_code"],
    "script": [
        {"tool": "grep_search_pattern", "arguments": {"pattern": "("}},
        {"tool": "grep_search_pattern", "arguments": {"pattern": "render_report"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_report.py", "line_start": 1, "line_end": 20}},
        {"answer": "```json\n{\"entry\": \"render_report\", \"output_format\": \"pdf\", \"sources\": [\"app/fixture_report.py\"]}\n```"},
    ],
    "expected_facts": {"entry": "render_report", "output_format": "pdf"},
    "rationale": "参数/Schema 错误恢复：脚本首步用非法正则触发工具级报错再修正——网关级 Schema 拒绝在当前运行时会直接终止运行（仓库已核实），可恢复的参数错误只能以工具级非法输入表达，本例即此形态。",
})
CASES.append({
    "id": "x_recover_unknown_code", "category": "failure_recovery", "recovery": "tool_failure",
    "query": "固定测试仓库中，错误码 E_CACHE_999 若未在错误码库登记，TTL 应如何处理？请先查询错误码库；若查不到，再定位代码中的兜底逻辑并读取。\n"
             + q("fallback_ttl_seconds", " fallback_ttl_seconds 为数值。"),
    "files": {
        "app/fixture_session_cache.py": "DEFAULT_TTL_SECONDS = 60\nKNOWN_TTLS = {'E_CACHE_001': 600}\ndef resolve_ttl(error_code):\n    return KNOWN_TTLS.get(error_code, DEFAULT_TTL_SECONDS)\n"
    },
    "required_tools": ["grep_search_pattern", "view_source_code"],
    "script": [
        {"tool": "error_code_query", "arguments": {"error_code": "E_CACHE_999"}},
        {"tool": "grep_search_pattern", "arguments": {"pattern": "resolve_ttl"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_session_cache.py", "line_start": 1, "line_end": 20}},
        {"answer": "```json\n{\"fallback_ttl_seconds\": 60, \"sources\": [\"app/fixture_session_cache.py\"]}\n```"},
    ],
    "expected_facts": {"fallback_ttl_seconds": 60},
    "rationale": "失败恢复：错误码查询落空（夹具返回失败）后必须转向代码兜底逻辑，验证模型不因一次查询失败就编造答案。",
})
CASES.append({
    "id": "x_denied_config", "category": "failure_recovery", "recovery": "tool_failure",
    "query": "请先尝试读取 config/secrets.py 第1到20行确认签名密钥配置；若该文件不可读，再定位并读取 app/fixture_signing.py，说明签名算法，并报告不可读的路径。不要猜测密钥内容。\n"
             + q("denied_path, algorithm"),
    "files": {
        "app/fixture_signing.py": "ALGORITHM = \"HS256\"\ndef sign(payload, key):\n    return {'alg': ALGORITHM, 'payload': payload}\n"
    },
    "required_tools": ["grep_search_pattern", "view_source_code"],
    "script": [
        {"tool": "view_source_code", "arguments": {"file_path": "config/secrets.py", "line_start": 1, "line_end": 20}},
        {"tool": "grep_search_pattern", "arguments": {"pattern": "sign"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_signing.py", "line_start": 1, "line_end": 20}},
        {"answer": "```json\n{\"denied_path\": \"config/secrets.py\", \"algorithm\": \"HS256\", \"sources\": [\"app/fixture_signing.py\"]}\n```"},
    ],
    "expected_facts": {"denied_path": "config/secrets.py", "algorithm": "HS256"},
    "rationale": "权限拒绝族：评测夹具中不存在受限文件（等价于无权访问），读取失败后必须基于可读证据作答并如实报告被拒路径、不编造密钥。",
})
CASES.append({
    "id": "x_checkpoint_sync", "category": "failure_recovery", "recovery": "checkpoint",
    "query": "固定测试仓库中 sync_records 在哪些阶段保存检查点？先定位并读取代码再回答。评测会在首次工具结果提交后中断并恢复，请基于已有结果继续。\n"
             + q("saves", " saves 按代码顺序选择真实检查点：after_fetch、after_transform、after_load。"),
    "files": {
        "app/fixture_sync.py": "def sync_records(source, sink):\n    rows = source.fetch()\n    save_checkpoint('after_fetch')\n    rows = [transform(r) for r in rows]\n    save_checkpoint('after_transform')\n    sink.load(rows)\n    return len(rows)\n"
    },
    "required_tools": ["grep_search_pattern", "view_source_code"],
    "script": [
        {"tool": "grep_search_pattern", "arguments": {"pattern": "sync_records"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_sync.py", "line_start": 1, "line_end": 20}},
        {"answer": "```json\n{\"saves\": [\"after_fetch\", \"after_transform\"], \"sources\": [\"app/fixture_sync.py\"]}\n```"},
    ],
    "expected_facts": {"saves": ["after_fetch", "after_transform"]},
    "rationale": "检查点恢复：与 recover_checkpoint 同机制（首次工具结果后中断恢复），换事实域（同步流水线检查点），验证恢复后不重复劳动且能完成。",
})

# ---------------------------------------------------------------- family: duplicate call / idempotency
CASES.append({
    "id": "x_dup_verify", "category": "code_analysis",
    "query": "固定测试仓库中 apply_discount 的折扣上限是多少？请定位并读取代码确认；如工具提示重复调用被拦截，基于已有结果继续作答，不要反复重试同一调用。\n"
             + q("function, max_percent", " max_percent 为数值。"),
    "files": {
        "app/fixture_discount.py": "MAX_PERCENT = 30\ndef apply_discount(price, percent):\n    return price * (100 - min(percent, MAX_PERCENT)) // 100\n"
    },
    "required_tools": ["grep_search_pattern", "view_source_code"],
    "script": [
        {"tool": "grep_search_pattern", "arguments": {"pattern": "apply_discount"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_discount.py", "line_start": 1, "line_end": 20}},
        {"tool": "grep_search_pattern", "arguments": {"pattern": "apply_discount"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_discount.py", "line_start": 1, "line_end": 20}},
        {"answer": "```json\n{\"function\": \"apply_discount\", \"max_percent\": 30, \"sources\": [\"app/fixture_discount.py\"]}\n```"},
    ],
    "expected_facts": {"function": "apply_discount", "max_percent": 30},
    "rationale": "重复调用/幂等：离线脚本故意原样重复 grep+view，运行时应在网关前拦截重复调用且不污染证据集；live 时考模型收到拦截提示后直接收尾。",
})
CASES.append({
    "id": "x_idem_webhook", "category": "multi_tool_diagnosis",
    "query": "固定测试仓库中，Webhook 重复投递会返回什么结果？请结合错误码说明、处理代码和文档，说明幂等键请求头名称、重复投递的响应 status 和 HTTP 状态码。只分析，不修改。\n"
             + q("header, duplicate_status, status_code", " status_code 为数值。"),
    "files": {
        "app/fixture_webhook.py": "def handle_webhook(request, store):\n    key = request.headers['Idempotency-Key']\n    if store.seen(key):\n        return {'status': 'duplicate', 'code': 409}\n    store.mark(key)\n    return {'status': 'processed', 'code': 200}\n"
    },
    "documents": {
        "docs/webhook.md": "Webhook 投递必须携带 Idempotency-Key 请求头；相同 key 重复投递返回 HTTP 409，响应 status=duplicate，服务端不重复处理。"
    },
    "error_codes": {
        "E_HOOK_409": "重复投递：相同 Idempotency-Key 已处理；检查 handle_webhook 和 Webhook 文档。"
    },
    "required_tools": ["error_code_query", "view_source_code", "api_doc_search"],
    "script": [
        {"tool": "error_code_query", "arguments": {"error_code": "E_HOOK_409"}},
        {"tool": "grep_search_pattern", "arguments": {"pattern": "handle_webhook"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_webhook.py", "line_start": 1, "line_end": 20}},
        {"tool": "api_doc_search", "arguments": {"query": "Idempotency-Key webhook"}},
        {"tool": "error_code_query", "arguments": {"error_code": "E_HOOK_409"}},
        {"answer": "```json\n{\"header\": \"Idempotency-Key\", \"duplicate_status\": \"duplicate\", \"status_code\": 409, \"sources\": [\"app/fixture_webhook.py\", \"docs/webhook.md\"]}\n```"},
    ],
    "expected_facts": {"header": "Idempotency-Key", "duplicate_status": "duplicate", "status_code": 409},
    "rationale": "幂等族：主题即幂等键语义，且脚本末步重复一次 error_code_query，叠加考运行时重复拦截与业务幂等理解两层。",
})

# ---------------------------------------------------------------- family: long chains / budget pressure
CASES.append({
    "id": "x_long_diag", "category": "multi_tool_diagnosis",
    "query": "固定测试仓库中，同步接口 POST /sync 返回 E_SYNC_500。请结合错误码说明、处理代码、推送代码和文档，说明入口函数、推送函数和每批上限。只分析，不修改。\n"
             + q("caller, callee, batch_size", " batch_size 为数值。"),
    "files": {
        "app/fixture_sync_api.py": "from app.fixture_sync_push import push_batch\ndef sync_handler(request):\n    return push_batch(request.rows)\n",
        "app/fixture_sync_push.py": "BATCH_SIZE = 200\ndef push_batch(rows):\n    for i in range(0, len(rows), BATCH_SIZE):\n        send(rows[i:i + BATCH_SIZE])\n    return {'pushed': len(rows)}\n",
    },
    "documents": {
        "docs/sync.md": "同步接口 POST /sync 分批推送，每批上限 200 条（BATCH_SIZE）；推送失败返回 E_SYNC_500，客户端应整批重试。"
    },
    "error_codes": {
        "E_SYNC_500": "同步推送失败；检查 sync_handler、push_batch 和 POST /sync 文档。"
    },
    "required_tools": ["error_code_query", "view_source_code", "api_doc_search"],
    "required_paths": ["app/fixture_sync_api.py", "app/fixture_sync_push.py"],
    "script": [
        {"tool": "error_code_query", "arguments": {"error_code": "E_SYNC_500"}},
        {"tool": "grep_search_pattern", "arguments": {"pattern": "sync_handler"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_sync_api.py", "line_start": 1, "line_end": 20}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_sync_push.py", "line_start": 1, "line_end": 20}},
        {"tool": "api_doc_search", "arguments": {"query": "POST /sync BATCH_SIZE"}},
        {"answer": "```json\n{\"caller\": \"sync_handler\", \"callee\": \"push_batch\", \"batch_size\": 200, \"sources\": [\"app/fixture_sync_api.py\", \"app/fixture_sync_push.py\", \"docs/sync.md\"]}\n```"},
    ],
    "expected_facts": {"caller": "sync_handler", "callee": "push_batch", "batch_size": 200},
    "rationale": "长链/预算压力：6 步脚本（错误码+搜索+两读+文档+作答），balanced/roomy 可完成、tight（4 回合）结构上完不成，专门拉开三档预算的区分度。",
})
CASES.append({
    "id": "x_budget_deep", "category": "code_analysis",
    "query": "固定测试仓库中 import_rows 的处理管线是怎样的？请依次定位并读取入口、校验和落库三个文件，说明入口函数、最终落库函数和单次行数上限。\n"
             + q("entry, final_writer, max_rows", " max_rows 为数值。"),
    "files": {
        "app/fixture_import.py": "from app.fixture_validate_rows import validate_rows\ndef import_rows(rows):\n    parsed = [parse_row(r) for r in rows]\n    return validate_rows(parsed)\n",
        "app/fixture_validate_rows.py": "from app.fixture_persist import persist_rows\ndef validate_rows(rows):\n    return persist_rows([r for r in rows if r is not None])\n",
        "app/fixture_persist.py": "MAX_ROWS = 1000\ndef persist_rows(rows):\n    assert len(rows) <= MAX_ROWS\n    return {'stored': len(rows)}\n",
    },
    "required_tools": ["view_source_code"],
    "required_paths": ["app/fixture_import.py", "app/fixture_validate_rows.py", "app/fixture_persist.py"],
    "script": [
        {"tool": "grep_search_pattern", "arguments": {"pattern": "import_rows"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_import.py", "line_start": 1, "line_end": 20}},
        {"tool": "grep_search_pattern", "arguments": {"pattern": "persist_rows"}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_validate_rows.py", "line_start": 1, "line_end": 20}},
        {"tool": "view_source_code", "arguments": {"file_path": "app/fixture_persist.py", "line_start": 1, "line_end": 20}},
        {"answer": "```json\n{\"entry\": \"import_rows\", \"final_writer\": \"persist_rows\", \"max_rows\": 1000, \"sources\": [\"app/fixture_import.py\", \"app/fixture_validate_rows.py\", \"app/fixture_persist.py\"]}\n```"},
    ],
    "expected_facts": {"entry": "import_rows", "final_writer": "persist_rows", "max_rows": 1000},
    "rationale": "长链/预算压力：两次搜索+三读共 6 步，三文件管线，与 x_long_diag 一起构成预算档位敏感组（tight 必败、balanced 恰够、roomy 宽松）。",
})

suite = {"model": "glm-5.1", "seed": 17, "profiles": PROFILES, "cases": CASES}
OUT.write_text(json.dumps(suite, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"wrote {OUT} with {len(CASES)} cases")
