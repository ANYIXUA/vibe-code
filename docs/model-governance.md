# CodeAgent 模型治理策略

这份文档用于把模型网关从“能调用”推进到“可受控试点”。模型能力是 CodeAgent 的增强项，不是核心任务链路的硬依赖；但一旦在内网试点里启用，就必须有脱敏、预算、熔断、审计和降级策略。

## 治理目标

模型治理覆盖七类控制：

- 提示词脱敏：避免把密钥、Token、手机号、身份证、连接串等敏感信息直接发给模型。
- prompt token 上限：防止超长上下文导致成本和延迟失控。
- 日 token 预算：限制试点阶段每日模型调用规模。
- 月成本预算：给模型服务留出财务边界。
- 熔断开关：模型服务异常时避免拖垮主链路。
- 降级策略：模型不可用时继续返回本地降级报告。
- 调用审计：记录模型调用节点、任务、输入摘要、输出摘要和失败原因。

## 配置项

建议生产试点至少配置：

```env
MODEL_PROMPT_REDACTION=strict
MODEL_MAX_PROMPT_TOKENS=6000
MODEL_DAILY_TOKEN_BUDGET=500000
MODEL_MONTHLY_COST_BUDGET=1000
MODEL_CIRCUIT_BREAKER_ENABLED=true
MODEL_FALLBACK_ENABLED=true
MODEL_AUDIT_ENABLED=true
```

这些配置会进入 `model_status()` 的 `governance` 字段，也会被 `python -m app.cli.evaluate_readiness --pretty` 纳入试点就绪评估。

## 状态判断

`evaluate_model_governance()` 会输出：

- `status`：`passed` 或 `warning`。
- `ready_for_pilot`：是否满足受控试点所需的模型治理条件。
- `missing_controls`：缺失的治理项。
- `controls`：当前治理配置快照。

默认开发环境允许模型未配置，并通过本地降级报告继续跑核心链路；但如果要把模型能力作为内网试点能力，就需要让治理状态变成 `passed`。

## 面试讲法

这块可以这样讲：

“我没有只接一个模型 API key，而是把模型调用当成一个需要治理的外部能力。系统会检查模型网关、脱敏策略、prompt token 上限、日 token 预算、月成本预算、熔断、审计和降级策略。模型不可用时核心任务链路还能走本地降级报告；如果要进入内网试点，readiness 会要求模型治理策略配置齐全，避免把成本、敏感数据和外部服务故障风险带进生产流程。”
