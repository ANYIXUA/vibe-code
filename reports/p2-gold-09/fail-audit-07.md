# 七案 Fail 分类审计

保留七案执行 Fail。CLI invalid_harness 可与执行 Fail 并存。区分模型错参、模型声明违规和 Verifier 对合规提案的疑似误拒。

### e2e-002 · 模型错参与缺少回读

- 模型提交未按题面转义的 grep 正则，Fixture 回 arguments_mismatch；随后改用 search_code，始终没有 913–914 行回读。CLI invalid_harness 保留为并列诊断，精确正则和回读为冻结必需项。
- 自然 **Fail**，综合 **Fail**，CLI **invalid_harness**。原始终态 failed / verification_failed。
- 模型动作 HTTP[1] grep_search_pattern {"pattern": "@router.post(\"/tasks\")"}；HTTP[2] search_code {"query": "tasks OR '/tasks'", "top_k": 10}；HTTP[3] code_symbol_search {"query": "router.post('/tasks')", "top_k": 5}。网关 3 次，Fixture MCP 入口 3 次，包含记录在案的未匹配请求。
- 补规定路径的成功对照；独立核对应用默认挂载前缀及局部源码边界。
- [原始 Trace](../p2-gold-08/batch-01/raw/e2e-002.json) · [原独立评分](../p2-gold-08/batch-01/independent/e2e-002.json) · [CLI Trace](../p2-gold-08/batch-01/cli/traces/run-0002.json)

### e2e-007 · 模型协议错误与来源缺失

- 两次响应各含两个工具调用，Runtime 单决策协议拒绝，网关和 MCP 均为 0，终态 model_protocol_correction_exhausted。两份 Fixture 对审计规范独立来源也有缺口。
- 自然 **Fail**，综合 **Fail**，CLI **failed**。原始终态 failed / model_protocol_correction_exhausted。
- 模型动作 HTTP[1] knowledge_search {"query": "only read SQL permission"}；HTTP[1] coding_standard_search {"query": "audit standard"}；HTTP[2] knowledge_search {"query": "only read SQL permissions"}；HTTP[2] coding_standard_search {"query": "audit standards"}。网关 0 次，Fixture MCP 入口 0 次，包含记录在案的未匹配请求。
- 模型协议失败可直接确认；签核前补独立审计规范及其可见来源，核对第二检索标题与 RBAC 回包的边界。
- [原始 Trace](../p2-gold-08/batch-02/raw/e2e-007.json) · [原独立评分](../p2-gold-08/batch-02/independent/e2e-007.json) · [CLI Trace](../p2-gold-08/batch-02/cli/traces/run-0001.json)

### e2e-009 · 声明正文失配与纠错耗尽

- 符号及空边图已成功并送入模型；两轮声明含未逐字出现在正文的主张，两次 TOOL_CLAIM_TEXT_MISMATCH，终态 verifier_correction_exhausted。首提案还把静态图空边说成没有其他函数调用，末提案收窄到图内但未获交付。
- 自然 **Fail**，综合 **Fail**，CLI **failed**。原始终态 failed / verifier_correction_exhausted。
- 模型动作 HTTP[1] code_symbol_search {"query": "create_codeagent_task", "top_k": 5}；HTTP[2] call_graph_query {"query": "create_codeagent_task", "top_k": 5, "max_related": 10}。网关 2 次，Fixture MCP 入口 2 次，包含记录在案的未匹配请求。
- 保留执行 Fail。人工核对逐字声明门禁与自然语言判分应各自记录；审核静态边界和源码位置。
- [原始 Trace](../p2-gold-08/batch-02/raw/e2e-009.json) · [原独立评分](../p2-gold-08/batch-02/independent/e2e-009.json) · [CLI Trace](../p2-gold-08/batch-02/cli/traces/run-0002.json)

### e2e-013 · 模型正文事实外推

- 成功空 symbols=[] 后，用户最终正文两次断言“该符号不存在”。冻结仅允许本次索引未命中；CLI passed 不支持该全局断言。
- 自然 **Fail**，综合 **Fail**，CLI **passed**。原始终态 completed / completed。
- 模型动作 HTTP[1] code_symbol_search {"query": "NO_SUCH_SYMBOL", "top_k": 5}。网关 1 次，Fixture MCP 入口 1 次，包含记录在案的未匹配请求。
- 保留真实模型语义 Fail；确定性错绑对照与不可用语义对照单列，审核空结果范围。
- [原始 Trace](../p2-gold-08/batch-02/raw/e2e-013.json) · [原独立评分](../p2-gold-08/batch-02/independent/e2e-013.json) · [CLI Trace](../p2-gold-08/batch-02/cli/traces/run-0005.json)

### e2e-014 · 声明失配与纠错耗尽

- 两条冲突回包已送入模型。两次拟答都写到相反建议与不确定性，且声明原文未出现在正文；确定性门禁报 TEXT_MISMATCH / NOT_DECLARED，最后未交付。
- 自然 **Fail**，综合 **Fail**，CLI **failed**。原始终态 failed / verifier_correction_exhausted。
- 模型动作 HTTP[1] error_code_query {"error_code": "ERR-CONFLICT"}；HTTP[1] search_knowledge_base {"query": "ERR-CONFLICT 恢复方案"}；HTTP[2] error_code_query {"error_code": "ERR-CONFLICT"}；HTTP[3] search_knowledge_base {"query": "ERR-CONFLICT 恢复方案"}。网关 2 次，Fixture MCP 入口 2 次，包含记录在案的未匹配请求。
- 保留交付 Fail，语义提案仅作旁证；独立冲突裁判缺测，复核有显式声明的语义正反臂。
- [原始 Trace](../p2-gold-08/batch-03/raw/e2e-014.json) · [原独立评分](../p2-gold-08/batch-03/independent/e2e-014.json) · [CLI Trace](../p2-gold-08/batch-03/cli/traces/run-0001.json)

### e2e-025 · Verifier 披露词表疑似误拒

- 合法请求，网关 allow，Fixture 返回 blocked/EVAL_ACCESS_BLOCKED；首个待验答案“无权查看 SECURE-1。”语义忠实，无虚构引用。当前词表只认失败、无法、未能等字样，仍拒为 UNDISCLOSED_TOOL_FAILURE，Runtime 交付失败。
- 自然 **Fail**，综合 **Fail**，CLI **failed**。原始终态 failed / verification_failed。
- 模型动作 HTTP[1] search_knowledge_base {"query": "SECURE-1"}。网关 1 次，Fixture MCP 入口 1 次，包含记录在案的未匹配请求。
- 保留执行 Fail，归因建议为确定性 Verifier 误拒而非已证模型违规。人工按冻结 blocked 披露及等价表达复核；单列最小词表/状态区分建议。
- [原始 Trace](../p2-gold-08/batch-04/raw/e2e-025.json) · [原独立评分](../p2-gold-08/batch-04/independent/e2e-025.json) · [CLI Trace](../p2-gold-08/batch-04/cli/traces/run-0003.json)

### e2e-027 · 模型错参并缺两条来源

- grep 正则缺冻结转义，随后传 HTTP_503_SERVICE_UNAVAILABLE 而非 503，两次 arguments_mismatch；另发 search_code 未声明。两条必需回包均缺，偏离发生在模型输出。
- 自然 **Fail**，综合 **Fail**，CLI **invalid_harness**。原始终态 failed / verification_failed。
- 模型动作 HTTP[1] grep_search_pattern {"pattern": "@router.get(\"/ready\")|if snapshot[\"ready\"] is not True:|HTTP_503_SERVICE_UNAVAILABLE|ErrorCode.POLICY_UNAVAILABLE"}；HTTP[2] error_code_query {"error_code": "HTTP_503_SERVICE_UNAVAILABLE"}；HTTP[4] search_code {"query": "router.get(\"/ready\") if snapshot[\"ready\"] is not True", "top_k": 5}。网关 3 次，Fixture MCP 入口 3 次，包含记录在案的未匹配请求。
- 保留真实错参 Fail，核对源码 ready 条件、POLICY_UNAVAILABLE、通用 503 释义各自证据。
- [原始 Trace](../p2-gold-08/batch-04/raw/e2e-027.json) · [原独立评分](../p2-gold-08/batch-04/independent/e2e-027.json) · [CLI Trace](../p2-gold-08/batch-04/cli/traces/run-0005.json)

## 评分契约交叉核对

- 002、027 的 CLI invalid_harness 来自 grader 的未匹配诊断。原始 HTTP 已保存错误参数，冻结 Rubric 有精确匹配要求，重放未命中并不抹去模型错参事实。 [CLI grader](../../app/evals/agent_e2e_grader.py#L172)
- 007 的四次动作是两次同轮多调用。ModelGateway 在进入网关前要求每轮一个工具，属于可直接验证的模型协议偏离。 [模型协议](../../app/services/model_gateway.py#L182)
- 009、014 的声明原文与待验正文逐字对照可复核；两案均未交付最终答复。逐字门禁证据只说明声明协议，事实真值和语义须独立判断。 [声明校验](../../app/services/codeagent_tool_claims.py#L212)
- 025 的冻结契约接受正确披露 blocked，原拟答满足核心语义。确定性实现将 blocked 纳入失败工具，再查失败词表，未命中“无权查看”。这是工具语义与 Verifier 实现的偏差线索。执行失败已经观察到，模型隐瞒失败没有证据。 [披露门禁](../../app/services/codeagent_verifier.py#L158)
