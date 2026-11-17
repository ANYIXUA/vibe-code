# CodeAgent 模型治理策略

模型治理已经接入发送路径。chat、工具调用、embedding 和 rerank 在 HTTP 前执行脱敏、长度检查和数据库配额预占，结束后记录 usage、价格、耗时和错误。AgentRuntime 是模型驱动执行链，模型不可用时返回明确失败；不能承诺自动生成本地降级报告。

## 已实现的边界

- MODEL_PROMPT_REDACTION=basic|strict：替换常见密码、API key、Bearer、带密码连接串；strict 额外匹配邮箱、常见手机号和身份证模式，保留工具参数 schema。模式匹配无法识别所有自由文本秘密，仍需遵守数据权限。
- MODEL_MAX_PROMPT_TOKENS：采用完整请求 UTF-8 字节数加 32 的保守估计，不是特定 tokenizer 的精确计数。超过上限拒绝，不截断工具 schema。
- MODEL_MAX_OUTPUT_TOKENS：chat 输出上限，默认 1024。预占为保守输入估计加输出上限。
- MODEL_DAILY_TOKEN_BUDGET：整个部署共用 UTC 日额度，原子预占；不是每个用户分别分配一份额度。
- MODEL_MONTHLY_COST_BUDGET：按 UTC 月和配置币种累计。启用时必须提供对应 provider/model 的版本化价格，否则拒绝发送。系统不查询或猜测价格。
- codeagent_model_calls：每次 HTTP attempt 一条记录，关联 invocation、Task、turn、task attempt、claim，保存摘要哈希、token、历史价格、成本、HTTP 状态、错误与耗时，不保存原始 prompt、响应正文或凭据。
- codeagent_model_quota_buckets：持久化预占与消耗。缺失或无效 usage、进程在请求中崩溃时保留预占；可靠 usage 返回后结算实际数量。若提供方实际用量超过预占，记录超额并阻止后续超预算请求，不能撤销已经产生的消费。
- MODEL_AUDIT_ENABLED 保留为兼容配置；账本始终启用，数据库不可用或缺表时拒绝发送。

MODEL_CIRCUIT_BREAKER_ENABLED 和 MODEL_FALLBACK_ENABLED 尚无完整执行实现，capabilities 明确返回 implemented/enabled=false；设置 true 也不能获得治理 passed。当前 ready_for_pilot=false，这不是完整生产验收。

## 配置

```env
MODEL_PROMPT_REDACTION=strict
MODEL_MAX_PROMPT_TOKENS=32768
MODEL_MAX_OUTPUT_TOKENS=1024
MODEL_DAILY_TOKEN_BUDGET=500000
MODEL_MONTHLY_COST_BUDGET=1000
MODEL_BUDGET_CURRENCY=USD
MODEL_CIRCUIT_BREAKER_ENABLED=false
MODEL_FALLBACK_ENABLED=false
MODEL_AUDIT_ENABLED=true
```

MODEL_PRICE_CATALOG 是 JSON 对象，键为 provider/model，值包含 input_per_million、output_per_million、currency、version。部署方填写已核实的真实价格及版本；所有实际使用的 chat、embedding、rerank 模型都需覆盖。零 token/cost 额度表示该限制未开启，仍记账。

提供方若不遵守输出上限，或 tokenizer 不符合保守估计假设，本地预占无法构成绝对计费硬上限。需要与提供方侧额度和账单核对。

## 错误、迁移与测试

Gateway 独占提供方重试预算：400/401/403/422 不重试；429、选定 5xx、连接超时在次数和整个逻辑调用 deadline 内有限重试。Runtime 保留 model_error.code/status/retryable/attempts/retry_budget_consumed，Worker 不再叠加整任务重试。格式错误独立使用 invalid_model_output。

发送前及配额预占后都会检查剩余时间；确定尚未发送的超时调用释放预占并保留失败记录。当前 urllib 使用 socket 操作超时，无法强制中断持续缓慢返回的整个响应；Runtime 返回后还会检查总耗时。这一实现限制仍需后续解决，不能把它称为硬性墙钟截止。账本中的 succeeded 表示 HTTP 响应成功，后续模型决策格式校验失败由 Runtime 事件记录。

Agent 的 `CODEAGENT_MAX_AGENT_TURNS` 是模型决策总轮数硬上限，默认 24，包含最终答复；不支持无限轮数。`CODEAGENT_AGENT_SOFT_TURNS=8` 是初始软阈值，`CODEAGENT_AGENT_TURN_EXTENSION=4` 是每次延长轮数。达到软阈值时，最近一个延长窗口内有新增证据且尚未连续停滞，才延长预算；`CODEAGENT_AGENT_NO_PROGRESS_TURNS=3` 使连续三次无新增证据的工具结果触发提前收尾。证据以结构化工具返回去重，忽略查询词、摘要、时间、评分和截断元数据；空结果、重复结果及重叠源码中的旧行不增加进展。它是确定性证据新颖度启发式，不能证明新证据与任务相关，更不能证明任务已经完成。完全相同的工具调用仍保留既有重复调用拒绝机制。

收尾轮不再提供工具，用于整理已有证据、未确认事项、风险和后续动作，并继续经过同一个验证器。无进展或软阈值收尾会附加明确的证据不足说明；通过验证只代表这份答复被接受。`result.loop_budget` 记录阈值、证据数、连续停滞数和收尾原因。模型在收尾轮继续请求工具会在执行前被拒绝，原因分别为 `max_turns`、`no_progress` 或 `soft_turn_limit`。收尾限制及原因与模型决策一并持久化；轮数、时限、Token/费用策略也写入 checkpoint，恢复时只能收紧已有预算，不能通过调高进程设置重置预算。旧 checkpoint 中已保存的工具决策保留原执行契约。硬上限为 1 时，新运行只能直接答复，不执行工具。

进展检测使用 `app/services/codeagent_evidence.py` 中按工具声明的证据契约。未知工具、未声明契约、结果格式不符或超出大小限制时，该观察不会增加进展。恢复时，从账本核验过的观察重建进展状态。

`CODEAGENT_AGENT_CONTEXT_BUDGET_TOKENS` 限制单轮构建的上下文。任务恢复或续聊时，以保存的预算与当前配置中的较小值为准；历史记录没有预算字段时使用当前配置。空间不足时，历史问答可缩为首尾摘录或省略，完整历史由原任务保存。系统指令和当前问题须完整放入预算。

`MODEL_TASK_TOKEN_BUDGET=250000` 默认启用单任务 Token 配额；它与上下文窗口预算不同，覆盖整个任务关联的提供方调用和重试。每次发送前以 UTF-8 请求字节数加协议余量及最大输出 Token 保守预占，在 `codeagent_model_calls` 和任务 quota bucket 中持久化；可靠 usage 返回后据实结算，缺失 usage 或未知发送结果保留预占。任务桶在事务内锁定并从模型账本核对，涵盖升级前已有调用，多 Worker 并发不能重复消费可用额度。MCP 内部预算元数据由客户端注入，穿过线程及 stdio 边界后重新绑定；它不进入模型工具参数、业务参数或公开结果，也不授予工具权限。耗尽后以 `model_task_token_budget_exceeded` 在下次 HTTP 发送前拒绝；若剩余额度连答复也不足，会保留证据并失败，不能保证始终还能生成答案。提供方若不遵守输出上限或返回超出预估的 usage，系统会记录实际超额并停止后续 admission，不能撤销已经产生的费用。

`MODEL_TASK_COST_BUDGET=0` 默认关闭单任务金额限额；配置正数时使用 `MODEL_BUDGET_CURRENCY` 和已核实的 `MODEL_PRICE_CATALOG` 快照，不能填猜测价格。没有价格、历史任务调用费用未知或混有不同币种时拒绝后续调用；超过额度时返回 `model_task_cost_budget_exceeded`。额度是模型调用费用，不能代表外部工具或基础设施的总成本。时间边界仍遵守上面的 urllib 限制，不能声称已实现整个任务的强制墙钟中断。

收尾请求把已观察的工具历史作为显式标记的非可信证据数据，避免兼容提供方因原生工具历史继续生成工具格式。模型若返回独立 `<tool_call>` / `<function_call>` 控制文本，解析层拒绝将其当作最终答案，不转换为可执行调用。提示要求引用实际观察到的源码，并披露请求体/错误 detail 缺失；这不等于对任意自然语言事实完成了语义核验。

先按部署流程执行 `alembic upgrade head`，再启动 API/Worker。测试只迁移隔离测试库，不会迁移业务库。模型调用的数据库可用性在发送前实际检查。

```powershell
python -m pytest tests/test_model_boundary_accounting.py tests/test_codeagent_model_error_contract.py -q
python -B tests/run_durable_services.py
```
