# 分层 Prompt Builder 开发任务与验收

> 当前状态：**全部待实施**；此表仅是开发计划，不是已完成验收记录。

| 任务 | 对应规格 | 主要工作 | 验收要求 | 状态 |
| --- | --- | --- | --- | --- |
| T01 固化现有 Prompt 基线 | FR-01/02/03/04/05/08 | 提取各模式实际模型消息及内容来源，标记重复/冲突 | 基线可复现；未修改旧快照 | 待实施 |
| T02 定义六个基础职责 | FR-01/02/03/05 | 从现有 `agent_system.md` 梳理 Identity/Task/Tools/Safety/Evidence/Response | 规则覆盖对照可审计，权限/证据规则没有遗失 | 待实施 |
| T03 实现 PromptBuilder | FR-03/08 | 确定顺序、动态输入校验、版本与 SHA-256 | 同输入确定性相同，非法模板明确失败 | 待实施 |
| T04 接入探索和收尾 | FR-03/04/05 | 合并 Runtime 指令，收尾保留稳定规则且仍无工具 | 真实模型消息回归、No Progress/预算/Verifier 正常 | 待实施 |
| T05 Skill/Project 信任边界 | FR-06 | 保留 Skill 快照；项目规则仅预留接口，不自动启用 | 恶意项目/Skill 文本不改变真实工具授权 | 待实施 |
| T06 Checkpoint/版本兼容 | FR-07/08 | 保存 Prompt 版本/摘要，恢复锁定旧规则 | 旧快照可恢复，更新模板不改旧任务规则 | 待实施 |
| T07 默认关闭开关与 A/B 评测 | FR-09/10 | 配置、回滚、固定任务集对照 | 全量相关回归通过，可靠性不退化 | 待实施 |

## 建议优先运行的现有测试

```bash
python -m pytest tests/test_codeagent_prompts.py tests/test_codeagent_dynamic_loop.py tests/test_codeagent_adaptive_budget.py tests/test_codeagent_durable_execution.py -q
```

另外针对本次开发补充：探索/收尾文本对照、JSON finish/tool_claims、Verifier 拒绝和纠正、Skill、Web/附件、旧 Checkpoint/Worker 恢复、异常模板与非法项目规则等专项用例。

## 实施记录（实施后补充）

- 工作分支与代码提交：待实施
- 新增/修改测试与执行命令：待实施
- 旧版 Prompt vs 分层 Prompt 对照结果：待实施
- 成功率 / 模型轮次 / Token / Verifier 拒绝率 / P50-P95：待实施
- 已知风险及是否允许线上灰度：待实施（当前不允许）

## 开发边界

本 Spec 仅改变 Prompt 组织与装配方式；不修改 003 的并行调用能力、不绕过 ToolPolicyGateway、不弱化 Checkpoint 和 Verifier。建议按 T01–T07 顺序逐个验收，不进行一次性大规模重写。
