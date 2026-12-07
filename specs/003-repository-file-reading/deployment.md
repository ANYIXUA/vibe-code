# 仓库读取配置

启用前应用 Alembic 迁移，并为 API、Worker 和 MCP 进程配置同一数据库。功能开关为 `CODEAGENT_REPOSITORY_READING_ENABLED`，默认启用。

`REPOSITORY_SNAPSHOT_CACHE_DIR` 必须指向预先创建的绝对路径。快照准备进程需要写权限，发布后的文件以只读权限保存。容器与 K8s 的执行进程和 MCP 必须访问同一持久卷与路径。缓存缺失时按任务中已保存的提交重建。缓存生命周期独立于 PostgreSQL 中的当前仓库设置。

公开仓库使用匿名访问。私有仓库通过 `REPOSITORY_CREDENTIALS_FILE` 指定服务端 JSON 文件，其结构为租户 ID 到稳定账号 ID 到 GitHub token 的两层映射。凭据需要对目标仓库拥有 Contents read 权限。将文件以 Secret 只读挂载，限制服务账号读取。每次访问重新读取授权配置，撤销令牌后缓存读取也会重新验证。

网络策略允许访问 `api.github.com:443` 与 `codeload.github.com:443`。应用验证 DNS 和实际连接地址，禁止私网目标。归档重定向必须对应同仓库同提交的 GitHub codeload 地址。原有离线开关仍然生效。

默认准备上限为 60 秒、100 MiB 下载、300 MiB 展开和 20,000 个归档条目。单文件上限为 5 MiB，每次最多返回 200 行及 16 KiB 原文。MCP 和 Observation 的更小预算继续约束结果。子模块和 LFS 对象显示内容未取得。

停用时将功能开关设为 false 并同步重启 API、Worker、MCP。已保存地址、任务绑定及执行记录保留，读取返回停用状态。重新启用后使用既有绑定恢复。

设置和清除请求支持 `operation_id` 与 `expected_repository_version`。客户端对同一次提交重试时复用操作 ID，基于已知版本提交并发更新。地址设置与派发绑定在同一事务完成，下载在事务提交后执行。
