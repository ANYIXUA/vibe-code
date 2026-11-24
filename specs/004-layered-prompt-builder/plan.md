# 分层 Prompt Builder 实施方案

> 状态：设计完成、等待开发。以实施时本地最新代码为准；先做无行为变化的结构提取，再做可控优化。

## 一、现状与目标

现有：
```text
app/prompts/*.md → app/prompts/__init__.py 加载
    → AgentRuntime 组装基础 system + 模式/Skill/Web/附件/纠正指令
    → ContextBuilder.build_context() 生成模型消息
    → ModelGateway 发送
```

目标：
```text
六个基础职责（固定顺序和安全优先级）
    + Runtime 模块（探索/收尾/预算）
    + Skill 模块（存在已固定的 skill_snapshot 才加入）
    + Project 模块（首版接口预留，不自动启用）
    → PromptBuilder.render(...) 生成有效 system 文本及可追踪版本/摘要
    → ContextBuilder.build_context(...) → ModelGateway
```

基础职责仅用于组织规则，**不增加同一轮系统角色数**；输出仍以现有 OpenAI 兼容消息结构为主。

## 二、分阶段

### P0. 固化真实基线（必须先完成）

- 从 `tests/fixtures/codeagent_prompt_messages.json` 和真实 Runtime 构造的消息中记录：探索、收尾、Verifier 纠正、截断恢复、Skill 注入、Web 开关和附件场景。
- 明确当前 `agent_system.md`、`exploration.md`、`finalization.md` 之间的重复与冲突；标记不可丢失的安全/证据规则。
- 基线应核对**实际发给模型的消息**，而非仅比较 Markdown 文件内容；按结构和值做快照或稳定哈希。
- 不修改任何已有快照的预期，直到确认是受控行为变化。

### P1. 定义基础层和 PromptBuilder

- 在 `app/prompts/` 内将基础职责按六个命名片段维护，可采用 `base/` 子目录；文件名仅建议，按项目现有导入方式定。
- 新建 `PromptBuilder`（建议独立 `app/prompts/builder.py`），输入为可信 Runtime 信息、执行模式、已固定 Skill 和可选项目规则；输出 `effective_system_prompt`、`prompt_version`、`sha256`、模块清单。
- 顺序固定、职责不冲突；同一规则仅有一个权威来源，拼接结果可单元测试；未启用时沿用现有 `app.prompts` 接口。
- 提示词空文件、非法模板占位符等启动时失败；加载过程不读取未知工作目录，也不接收外部任意路径。
- 首轮尽可能保持原系统指令语义；任何删改必须记录理由和对应回归用例。

### P2. 探索/收尾模式和动态注入

- 保留 `turn_budget.md`、`exploration.md`、`finalization.md` 作为模式指令；把 Runtime 内多处分散的文本拼接逐步集中到同一个构建入口。
- 修复当前收尾可能替换整个基础 System Prompt 的结构问题：新模式采用 `base + finalization instructions`，但不因此重新开放工具；实际 `active_tools=[]` 的运行时约束保持不变。
- 继续支持现有 `completion_envelope`、`tool_claims`、纠正反馈、Web/附件任务提示和预算通知；按明确优先级合并，避免同一指令重复叠加。
- 保留普通问答不调用工具的路径以及强制收尾/证据不足时的部分交付。

### P3. Project 与 Skill 信任边界

- Skill 沿用 `request.skill_snapshot` 的版本和 hash，恢复时沿用原快照，不重新载入最新 Skill。
- Project 仅设计可扩展结构（如 project instruction snapshot + 来源 + hash）；**第一版不自动扫描 AGENTS.md/CLAUDE.md**。
- 后续启用必须另做独立审查：路径限制、来源信任、注入隔离、Token 限额、多个项目规范冲突规则。项目文本是任务背景，不能覆盖安全/权限/预算。
- 不从工具输出或历史对话中获取高优先级系统指令。

### P4. 版本化与恢复

- 对新任务记录 `prompt_version` 和有效 System Prompt 的 SHA-256，必要时记录组成模块与版本；不要记录 API Key、完整敏感内容到审计事件。
- 旧 Checkpoint **没有新字段也要能恢复**；恢复时优先读取已经持久化的有效提示词，不直接应用当前磁盘上的新模板。
- 收尾等特殊模式明确保存或可重建本任务开始时的 Prompt 版本，禁止因模板发布而中途换规则。
- 版本/哈希只辅助排查，不代替权限审批或证据验证。

### P5. 开关、测试和验收

建议新增默认关闭的配置，具体映射由 Settings 实际字段决定：

```env
CODEAGENT_LAYERED_PROMPT_ENABLED=false
```

- 功能关闭：新任务的模型消息与当前基线兼容。
- 功能开启：新任务使用分层组装；新老快照都可恢复。
- 项目自定义 Prompt 初始保持禁用，不与本次默认开关绑定。
- 回归：提示词快照、普通问答、代码改动、工具声明和 Verifier、Skill、Web/附件、No Progress、预算、Checkpoint 和 Worker 恢复。
- 以固定任务集对照成功率、工具选择、Token、模型轮次、Verifier 拒绝、延迟；若可靠性下降则不开启线上开关。

## 三、建议修改文件

`app/prompts/agent_system.md`、`app/prompts/__init__.py`、`app/prompts/{exploration,finalization,turn_budget}.md`（尽量保持原模板）、新增 `app/prompts/builder.py` 与基础片段、`app/services/codeagent_agent_runtime.py`、必要的配置与测试。

优先使用原有 `ContextBuilder`，不要顺带大改工具调用链、ToolPolicyGateway 或 Worker 架构。

## 四、风险与回滚

- 最大风险是文案调整导致模型行为变化；先对比真实发送消息，再小步开启。
- 规则冲突时基础安全/证据规范优先；最终强制停止工具仍须靠运行时工具列表和网关执行。
- 开关关闭只影响**新任务**，运行中的任务继续以已持久化版本安全恢复；必要时回退到旧模板和旧装配入口。
- `003-parallel-read-tools` 是独立 Spec，两项改动应独立测试、独立灰度，不一起改模型协议。
