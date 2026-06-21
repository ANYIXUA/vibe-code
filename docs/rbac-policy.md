# CodeAgent 用户级 RBAC 策略

这份文档说明 CodeAgent 从 “Agent Profile 工具边界” 继续推进到 “用户角色权限边界” 的设计。前者回答的是某个 Agent 能用哪些工具，后者回答的是某个用户角色能选择哪些 Agent、能触碰哪些工具。

## 为什么需要 RBAC

企业内网里的 Agent 不能只有一套通用权限。普通用户、研发、运维、DBA、审计员和管理员看到的能力应该不同：

- 普通用户可以做文档问答和低风险代码检索。
- 研发可以做接口排障，日志和工单需要确认。
- 运维可以查运行态信息，但中风险工具仍要审计。
- DBA 可以进入 SQL 分析助手，但只读 SQL 必须人工确认。
- 审计员主要看证据、规范和审计信息，不执行 SQL。
- 管理员可以配置平台，但敏感工具仍保持 `ask`，不能默认自动执行。

## 配置入口

RBAC 策略集中放在：

```text
config/rbac_policy.json
```

环境变量：

```env
RBAC_ENFORCED=true
RBAC_POLICY_PATH=config/rbac_policy.json
```

开发环境默认 `RBAC_ENFORCED=false`，readiness 会给出 warning；目标试点环境必须显式打开，并保留角色矩阵和越权拦截测试证据。

## 权限语义

RBAC policy 使用和 Agent Profile 一致的三种动作：

- `allow`：该角色可以自动使用低风险工具。
- `ask`：该角色可以发起，但必须走人工确认和审计。
- `deny`：该角色不能使用，后续强制拦截时应直接阻断。

当前策略会校验：

- 是否包含 `user`、`developer`、`operator`、`dba`、`auditor`、`admin` 六类角色。
- 每个角色是否声明可用 Agent Profile。
- 每个角色是否声明工具权限矩阵。
- policy 中引用的 Agent 和工具是否存在于 `opencode.json` 和工具注册表。

## 与 Agent Profile 的关系

两层权限叠加后，真实执行时应该取更保守的一侧：

```text
用户角色 RBAC
  -> 允许选择哪些 Agent Profile
  -> 允许哪些工具 allow / ask / deny

Agent Profile
  -> 当前 Agent 自己的工具边界

最终工具决策
  -> 任意一侧 deny 就 deny
  -> 任意一侧 ask 就 ask
  -> 两侧都 allow 才 allow
```

这一步已经把 RBAC 做成可配置、可校验、可进入 readiness 的策略门禁。后续接入企业 SSO、组织架构或多租户时，可以把登录用户的角色、团队、租户映射到这份 policy，再把决策接到 API 和 workflow 的强制拦截点。

## 面试讲法

可以这样讲：

“前面 Agent Profile 控制的是 Agent 自身能用哪些工具，但企业内网里还要看用户是谁。所以我又加了一层用户级 RBAC policy，把普通用户、研发、运维、DBA、审计员、管理员映射到可选 Agent 和工具权限。readiness 不再只看有没有 Agent Profile，而是检查 RBAC policy 是否存在、角色是否完整、引用的 Agent 和工具是否有效，并且要求试点环境显式打开 `RBAC_ENFORCED=true`。这样后续接 SSO 或组织架构时，有一个清晰的策略入口。”
