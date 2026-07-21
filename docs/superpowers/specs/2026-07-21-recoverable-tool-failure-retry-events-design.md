# Dynamic Agent 可恢复工具失败与重试事件设计

## 背景与已复现故障

任务 `59b8053d-5ac9-4b50-9614-d27b390257dd` 在排查 `/api/v1/code-agent/tasks` 的 422 问题时，前四次只读工具调用成功。第五次调用 `view_source_code` 时，模型传入不存在的路径 `app/routers/codeagent.py`。`ToolPolicyGateway` 正常返回 `allow`，MCP 执行层随后返回 `status=failed`、`error_code=MCP_EXECUTION_FAILED` 和 `file_path does not exist`。

当前 `AgentRuntime` 将所有 `failed` observation 直接转换成任务终态，导致一次可修正的文件路径错误终止整个任务。Worker 又把通用 `failed` 当成可重试异常，从头重跑非确定性的模型决策；`DatabaseEventSink` 从 sequence 1 重放时，在 sequence 4 遇到不同工具调用并抛出 `EventSequenceConflict`。最终 `last_error` 被序号冲突覆盖，控制台只能显示泛化的“请查看安全提示后重试”。

## 目标

1. 允许 Agent 从低风险只读工具的普通 MCP 执行失败中恢复，读取失败 observation 后修正路径或参数继续推理。
2. 保持安全终态不变：权限拒绝、非法请求、参数错误、冲突、人工拒绝和确定性沙盒错误不得被自动绕过。
3. 自动重试必须追加新的事件序号，保留上一轮失败证据，不与旧事件发生内容冲突。
4. 控制台对源码路径不存在给出准确、非敏感的提示，不再把普通执行失败描述成安全策略失败。
5. 不改变 `dynamic-agent-v1`、`ToolPolicyGateway`、Tool Ledger、SSE 协议和 RAG 检索边界。

## 方案选择

采用方案 A：运行时恢复、重试事件追加和控制台提示三处一起修复。

未采用的方案：

- 只增强模型提示词：无法消除模型路径幻觉，也不能修复事件重放冲突。
- 只把工具失败设为非重试：能够避免序号冲突，但一次无副作用的读取失败仍会终止用户任务。

## 运行时行为

### 可恢复失败

当 observation 同时满足以下条件时，不生成终态 `failed`：

- `status == "failed"`；
- `permission_action == "allow"`；
- 工具风险等级为 T0 或 T1；
- 错误不属于确定性沙盒错误。

运行时继续执行以下步骤：

1. 持久化现有 `tool_policy_decided` 和 `tool_call_completed` 事件。
2. 将经过公开投影和大小限制的失败 observation 作为 tool message 追加到模型上下文。
3. 进入下一 turn，让模型选择修正参数、换用其他工具或基于已有证据完成回答。
4. 现有重复 `tool_call_id` 和相同工具参数 fingerprint 检查继续生效，防止无限重复同一失败调用。
5. 达到 `max_turns` 或总 deadline 时仍按现有规则终止。

该规则同时应用于普通执行路径和人工确认后的 checkpoint 恢复路径，避免两条路径行为漂移。

### 不可恢复失败

以下状态继续立即终止：

- `permission_denied`；
- `invalid_arguments`；
- `invalid_request`；
- `conflict`；
- `HUMAN_REJECTED_TOOL_CALL`；
- `sandbox_unknown_tool`、`sandbox_patch_conflict`、`sandbox_sensitive_path`、`sandbox_path_blocked`、`sandbox_invalid_arguments`、`sandbox_write_disabled`、`sandbox_execution_disabled`。

T2/T3 工具的普通执行失败不自动恢复，避免在可能存在部分副作用时由模型盲目继续。

## Worker 重试与事件序号

`DatabaseEventSink` 的单次运行幂等检查保持不变。Worker 只要发现任务已有事件，新一次运行的起始 sequence 就使用该任务当前最大 sequence 加一，而不是重新从 1 开始。该规则同时覆盖自动重试、超时恢复和已被重新领取的旧消息。

数据流如下：

```text
首次运行事件 1..N
  -> 运行时或基础设施异常
  -> Worker 记录 retry_count / next_retry_at
  -> 重试开始于 sequence N+1
  -> 新一轮 workflow_started / dynamic_loop_started / 后续事件
```

人工确认恢复继续沿用 checkpoint 分支，并从现有最大 sequence 后追加。直接对 `DatabaseEventSink(start_sequence=1)` 重放同一个稳定事件的幂等契约不变。

## 控制台提示

`reportAdapter` 对 `MCP_EXECUTION_FAILED` 做安全分类：

- 公开 summary 表示 `file_path does not exist` 时，显示“请求的源码路径不存在，该次读取未修改任何文件。”
- 其他 MCP 执行失败显示“工具未能返回结果，请查看该步骤的公开错误摘要。”
- 权限、参数、超时和沙盒提示继续使用现有专用文案。

前端只读取已公开的 `error_code` 和 `summary`，不展示异常堆栈、绝对宿主路径、凭据或内部 raw payload。

## 测试设计

### Runtime

- 先返回 T1 `view_source_code` 的 `MCP_EXECUTION_FAILED`，再返回修正路径后的成功 observation，最后完成回答；断言任务完成且两次工具调用均被记录。
- T1 失败后模型重复相同参数；断言现有 duplicate guard 终止，避免死循环。
- 权限拒绝、非法参数和确定性沙盒错误继续生成原有终态。
- checkpoint 恢复后的 T1 普通执行失败也能进入下一 turn。

### Worker/Event Sink

- 已有事件时，断言 `_event_sink_start_sequence` 返回 `max(sequence) + 1`，覆盖自动重试和超时恢复。
- 首次执行无事件时仍从 1 开始。
- 直接稳定重放的 `DatabaseEventSink` 幂等测试保持通过。

### Console

- `view_source_code` 的文件不存在 observation 显示准确提示。
- 普通 `MCP_EXECUTION_FAILED` 使用通用工具失败提示。
- permission/invalid/sandbox 等现有提示无回归。

### 在线回归

重新提交原问题：

`接口 /api/v1/code-agent/tasks 报错 422，帮我排查并说明上线风险。`

验收条件：任务不因第一次错误源码路径直接终止；如果模型修正路径则完成回答；事件 sequence 严格递增；Worker 日志没有 `EventSequenceConflict`；控制台不把该错误描述成安全策略拒绝。

## 非目标

- 不自动猜测或重写模型传入的文件路径。
- 不为有副作用工具增加隐式重试。
- 不删除历史失败任务或历史事件。
- 不改变现有 RAG 路由、向量检索、rerank 或降级披露规则。
