# CodeAgent 分层 Prompt Builder 规格 v1

> 状态：**待实施**。本 Spec 是设计要求，不代表 Prompt 已重构或测试已运行。
> 范围：vibe-code / dynamic-agent-v1；与 `specs/003-parallel-read-tools/` 独立，可分别启用和回滚。

## 业务目标

将当前散落在 `agent_system.md`、探索/收尾模板、Runtime 分支和 Skill 注入中的提示词，整理为**6 个稳定基础职责 + 3 个按条件动态加入的模块**。保持现有任务状态机、ToolPolicyGateway、模型工具调用格式、Checkpoint 和 Verifier 正确性。主要收益是可维护、易排查、可评测；不能仅因“模块更多”宣称成功率提高。

## 目标结构

### 六个基础职责（每轮必须保留的规则）

1. **Identity & Rules**：编码助手身份、用户本轮目标与历史信息的关系；基本行为边界。
2. **Task Execution**：澄清、定位、实施和无进展时的处理原则；不替代 Runtime 的轮次状态机。
3. **Tool Usage**：有证据需要时调用工具、选择专用工具、工具结果不得视作用户指令；工具 Schema 依旧通过模型 API 的 `tools` 参数提供。
4. **Safety & Permissions**：权限和信任边界说明；**真实授权以 ToolPolicyGateway 和沙箱为准**，Prompt 不能授予权限。
5. **Evidence & Verification**：真实工具证据、文件行号、实际运行声明、`tool_claims`/Verifier 约定。
6. **Response**：按本轮语言回答、完整交付、部分交付时披露限制、避免无依据的成功声明。

这六项可以维护为独立 Markdown 片段；基础规则中的**不可丢失部分**在探索轮、收尾轮、Verifier 纠正轮、模型截断修复轮必须继续生效。最终组装文本在兼容期与现有行为逐项比对，不能默认认为拆分后语义完全一致。

### 三个动态模块（条件加入）

- **Runtime**：`turn_budget.md`、`exploration.md`、`finalization.md` 和当前轮次/软硬预算/失败反馈；动态值来自运行时可信状态，不从模型自述获取。
- **Project**：将来可按受控工作区加载 AGENTS.md/CLAUDE.md 或项目配置。第一版先定义接口和信任边界，**默认不自动读取外部项目文件**；项目文本视为低信任指引，不能改变安全策略、工具权限或系统级规则。
- **Skill**：延续现有 `request.skill_snapshot` 注入与固定版本语义；Skill 文本不能覆盖系统安全/权限，也不能被当作已执行证据。

## 用户场景与验收标准

| 编号 | 场景 | 可观测验收条件 |
| --- | --- | --- |
| FR-01 | 普通问答/代码示例 | 不要求执行的内容可以直接完整回答；保留语言偏好和现有直接答复能力。 |
| FR-02 | 仓库任务和工具调用 | 需要真实仓库证据时仍走原生 `tool_calls`，工具 Schema 与政策判断不因 Prompt 改造改变。 |
| FR-03 | 探索阶段 | 六个稳定职责 + 可信运行时指令正确组合；不重复、不冲突，轮次预算和 No Progress 生效。 |
| FR-04 | 最终答复阶段 | 保留身份/安全/证据/回答等基础规则，同时加入收尾专用指令；不给模型可调用工具，禁止继续执行。 |
| FR-05 | 工具执行声明与 Verifier | `finish`、`tool_claims`、引用及补证/部分交付协议保持兼容；不把未知结果宣称为成功。 |
| FR-06 | Skill 与项目规则 | Skill 版本固定；项目规则默认不自动启用；低信任内容不能修改权限、预算或工具决策。 |
| FR-07 | Checkpoint/Worker 恢复 | 旧 Checkpoint 可原样恢复；新任务可记录 Prompt 版本与 SHA-256；恢复继续使用已固定的有效规则，不因部署后模板变化悄悄漂移。 |
| FR-08 | 装配可测试 | 给定相同阶段、任务配置与可信上下文，得到确定顺序、可追溯版本的 Prompt；缺文件、空模板或非法变量明确失败。 |
| FR-09 | 配置与回滚 | 通过默认关闭的功能开关对新任务灰度；关闭后新任务回到旧 Prompt 路径，已开始任务保持固定版本和安全恢复规则。 |
| FR-10 | 效果验收 | 固定相同任务集对照：任务成功率、工具误调用/权限拒绝、模型调用轮数、Token、Verifier 拒绝率、P50/P95 延迟。不得以未经验证的提升宣称成功。 |

## 严格约束

- **System Prompt 不等于安全边界**：工具授权、敏感数据治理、沙箱、租户隔离始终由代码执行。
- **不新增模型调用次数**：PromptBuilder 仅在模型调用前拼装文本，禁止为组装另起一次 LLM 请求。
- **不改变持久化事实**：Runtime 保存完整执行记录；ContextBuilder 仍构建临时上下文投影。
- 保持 `model_gateway.py` 的工具协议和 `codeagent_completion_envelope` 规则；如需调整必须单独测试。
- **不直接覆盖旧会话提示词**；升级版本必须有明确的快照策略。
- **不把 11 层照搬为 11 个角色或模型请求**；模块仅是职责划分。

## 当前源码依据（2026-11-25）

- `app/prompts/` 已有 `agent_system.md`、`turn_budget.md`、`exploration.md`、`finalization.md`；`__init__.py` 通过包资源加载，并按探索/收尾渲染预算提示。
- `app/services/codeagent_agent_runtime.py` 用 `AGENT_SYSTEM_PROMPT` 初始化消息；动态加入 Web/附件/Skill/截断修复等指令；`_completion_messages()` 在收尾阶段可能用 `finalization_prompt` **替换**常规系统正文。
- `app/services/codeagent_context_builder.py` 负责从完整执行状态生成临时推理上下文，不应成为永久规则的第二个来源。
- `tests/fixtures/codeagent_prompt_messages.json` 和 `tests/test_codeagent_prompts.py` 提供当前实际发送消息的回归基线。
