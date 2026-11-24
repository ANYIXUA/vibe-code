# vibe-code｜对外展示与隐私安全检查

> **状态：尚未达到公开发布验收标准。** 本清单不能代替对 Git 历史、生产数据库或线上流量的安全审计。

## 目标与原则

对外展示分成两个独立产物：**公开源码作品集**与**隔离的线上 Demo**。保留 AgentRuntime、ToolPolicyGateway、MCP、Verifier、持久化恢复、测试等工程能力；移除个人身份、凭证和真实业务资料。不得将开发数据库、历史任务、附件及运维监控直接暴露给访客。

## 暴露面清单

| 检查对象 | 发布前动作 |
| --- | --- |
| 源码与配置 | 检查真实邮箱/电话/姓名、本地路径、内网 IP、token、SSH key、数据库/云服务凭证、内部 URL；检查前端构建产物及镜像层 |
| Git 历史 | 审计所有 commit 的 author/committer 邮箱、commit message、旧版文件、分支、tags、PR、Actions 日志与制品；删掉当前行**不会清除旧提交** |
| 数据库 | 排查用户、会话、任务、ToolCallLedger、checkpoint、model calls、audit logs、实体记忆、附件元数据 |
| Redis / 文件 | 排查 Stream、DLQ、缓存、沙盒快照、附件及临时目录 |
| 文档与演示素材 | 使用合成任务、脱敏 trace、公开语料；排查截图/录屏/日志中的用户名、客户和系统信息 |
| 公网资源 | API/Console 经反向代理发布；DB、Redis、管理 API、Docker socket、MCP 管理面、Grafana 管理入口不得直接公开 |

虚构的 `example.com` / `example.invalid` 邮箱以及专用于脱敏测试的合成手机号应保留，以维护安全测试覆盖。

## Git 源码公开建议

**优先用清理后的工作树创建一个新仓库，不要直接把原私有仓库切换为 Public**。已有私有 Git 历史可能含真实个人邮箱。重写原仓库历史可能波及所有分支、标签、协作者和现有部署记录，且 GitHub 可能仍保留缓存及 PR 引用；创建全新公开仓库更可控。

Windows PowerShell（在已验收分支上执行）：

```powershell
git status --short
git log --all --format='%h %an <%ae> %cn <%ce>' | Sort-Object -Unique
git log --all --name-only --format='' | Sort-Object -Unique
# 完成 secret/PII 审计后，导出不带 .git 的源码快照
git archive --format=zip --output=../vibe-code-showcase-src.zip HEAD
```

检查 ZIP 内容后，解压到**新目录**，在新目录执行 `git init -b main`，配置公开可用的提交身份（如 GitHub noreply 邮箱），创建**新的初始提交**，然后推送到新建的公开仓库。不要复制 `.git`，也不要 `git push --mirror`。GitHub 仓库的 owner 名称本身仍然可见；若希望隐藏个人账号归属，需要使用专门的公开组织/账号。

## 线上 Demo 的安全基线

1. **隔离**：独立 namespace、PostgreSQL、Redis、Secret、用户、Sandbox 工作区、域名；只写入合成演示数据。
2. **鉴权**：设置 `RBAC_ENFORCED=true`、`AUTH_BOOTSTRAP_ENABLED=false`。不要分享管理员账户。若设置 `AUTH_DEMO_ENABLED=true`，访客可以免原账户创建演示会话；只能在隔离环境且配置网关防滥用措施后启用。
3. **工具**：访客默认仅允许演示所需能力，不能查询真实日志、工单、SQL 或内部源码；先保持 `CODEAGENT_SANDBOX_WRITE_ENABLED=false`、`CODEAGENT_SANDBOX_EXECUTION_ENABLED=false`。要演示真实写入/执行，先完成容器、网络、权限、资源限制和工作区隔离的专项审计。
4. **费用与滥用**：在 Nginx/网关实施访问和请求速率限制，设置并验证模型使用额度与并发；`MODEL_TASK_COST_BUDGET=0` **不是**正数费用上限。对陌生访客优先使用受限访问，而不是完全匿名开放。
5. **凭证**：独立创建随机 JWT、数据库、模型 API、搜索 API、告警和隧道凭证；任何怀疑曝光的 Secret 都应轮换，而不只是从源码删除。
6. **审计**：验证跨用户/跨租户访问失败，错误响应、WebSocket、工具结果和日志不暴露内部数据；验证 TTL、数据删除和备份访问边界。

## 对外展示准入（每项必须验收）

- [ ] 源码、历史、作者邮箱、GitHub Actions、前端资产、镜像已完成 PII/secret 审计
- [ ] 新公开仓库为干净初始提交，不包含旧私有 Git 元数据
- [ ] 文档/图片/录屏/测试 trace 与 RAG 资料无真实个人或非授权业务内容
- [ ] 运行环境与私有开发环境隔离，测试用数据库和 Redis 全新初始化
- [ ] 验证权限策略、跨租户隔离、游客工具限制与公网反向代理配置
- [ ] 后端/前端/数据库迁移/发布回归均通过
- [ ] 访问限流、模型额度、日志保留和附件过期策略经过实际验证
- [ ] 公网不可访问数据库、缓存、容器运行时和管理后台

未验证的项目不能标记完成。当前仓库的正常功能和私有环境不应因为公开演示而被重置或删库。
