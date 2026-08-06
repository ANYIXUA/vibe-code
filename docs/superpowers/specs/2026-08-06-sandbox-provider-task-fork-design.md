# SandboxProvider 与任务树沙箱设计

## 背景

当前 `app/services/codeagent_sandbox.py` 同时承担命令校验、Docker 参数拼装、进程执行、超时清理和输出截断。`SandboxToolExecutor` 还会根据 `backend.mode` 选择命令，并直接通过 `WorkspaceBoundary` 读写宿主工作区。这个结构把 Docker 细节泄露给工具层，路径校验分散，也无法为一个父任务及其 fork 子任务稳定复用同一沙箱。

本次改造建立任务树级 `SandboxProvider` 抽象，完整实现父子任务持久化关系和 fork API。当前交付提供 local 与 Docker provider；E2B、Kubernetes 等后端只需实现 provider 契约并注册到工厂，工具层不再修改。

## 目标

1. 把沙箱生命周期、命令执行、文件读写从工具层抽成 provider 契约。
2. 所有工具只使用 `/mnt/user-data` 与 `/mnt/skills` 两个虚拟根。
3. 以小块 base64 原子写入文件，避免大 payload 进入单个 argv，并只使用 BusyBox 兼容参数。
4. 首次沙箱工具调用时才 acquire；父任务和所有 fork 后代继承同一 binding、工作区和互斥锁。
5. 命令输出保留首尾并截断中部；`read_file` 保留请求起点后的头部并提供继续读取位置。
6. 保持 Gateway、Ledger、Audit Outbox、Verifier 和 MCP 工具公开 schema 的现有治理边界。
7. 完成数据库迁移、API、单元/集成测试、文档、提交并推送 `codex/sandbox-provider`。

## 非目标

- 本次不实现 E2B 或 Kubernetes provider。
- 本次不开放任意 shell 工具；模型仍只能调用现有白名单工具。
- 本次不允许客户端自行选择 `sandbox_binding_id` 或宿主目录。
- 本次不把个人 `C:\Users\...\.codex\skills` 自动暴露给应用沙箱。
- 本次不自动合并 fork 子任务的 Git 分支；共享 binding 本身提供共享文件语义。

## 总体架构

采用任务树级 `SandboxLeaseManager`：

```text
root task ── sandbox_binding_id = root task id
    │
    ├── fork child ── inherits sandbox_binding_id
    └── fork child ── inherits sandbox_binding_id
                       │
ToolPolicyGateway ── trusted execution context
                       │
MCP sandbox handler ── SandboxLeaseManager.acquire(binding)
                       │
             ┌─────────┴──────────┐
             │ SandboxProvider     │
             ├─────────────────────┤
             │ LocalProvider       │
             │ DockerProvider      │
             └─────────────────────┘
                       │
        /mnt/user-data (rw) + /mnt/skills (ro)
```

`SandboxLeaseManager` 按 `sandbox_binding_id` 保存 lease state。state 包含 provider session、每个 binding 独立的可重入锁、最后使用时间和工作区映射。相同 binding 串行进入临界区，不同 binding 可以并行。

## 模块边界

### `app/services/codeagent_sandbox.py`

只保留与后端无关的类型和编排：

- `SandboxExecutionContext`：可信任务身份，包含 `task_id`、`parent_task_id`、`sandbox_binding_id`、`tenant_id`。
- `SandboxCommand`：argv、虚拟 cwd、环境白名单和 timeout。
- `SandboxResult`：返回码、stdout/stderr、超时、截断元数据、摘要和 policy。
- `SandboxFileRead` 与 `SandboxFileWrite`：受限文件传输结果。
- `SandboxSession`：provider 返回的不透明 session 引用。
- `SandboxProvider` Protocol：provider 必须实现的契约。
- `SandboxLease`：工具层可使用的后端无关 facade。
- `SandboxLeaseManager`：lazy acquire、binding 锁、复用和空闲释放。
- `create_sandbox_provider(settings)`：严格 backend 注册表；未知名称立即失败。

Provider 契约为同步接口，与当前同步 MCP handler 保持一致：

```python
class SandboxProvider(Protocol):
    name: str

    def acquire(self, spec: SandboxAcquireSpec) -> SandboxSession: ...
    def execute(self, session: SandboxSession, command: SandboxCommand) -> SandboxResult: ...
    def read_file(
        self, session: SandboxSession, path: SandboxResolvedPath, max_bytes: int
    ) -> SandboxFileRead: ...
    def write_file(
        self, session: SandboxSession, path: SandboxResolvedPath, content: bytes
    ) -> SandboxFileWrite: ...
    def release(self, session: SandboxSession) -> None: ...
```

### `app/services/codeagent_sandbox_providers.py`

实现 `LocalSandboxProvider` 与 `DockerSandboxProvider`。

Local provider 仅用于开发和只读场景，仍使用受限 argv、清洗环境、`shell=False` 和 Windows hidden-window flags。生产 mutation/execution 继续拒绝 local provider。

Docker provider 使用长生命周期容器：首次 acquire 时 create/start，后续工具通过 `docker exec` 运行。容器保持以下策略：

- `--network none`
- root filesystem `--read-only`
- `--cap-drop ALL`
- `no-new-privileges`
- 非 root UID/GID
- memory、CPU、PID limits
- `/tmp` 为 noexec/nosuid tmpfs
- `/mnt/user-data` 可读写
- `/mnt/skills` 只读
- 不转发模型、数据库、Redis、Git 或云凭证

容器名称由完整 binding 的 SHA-256 派生，binding 同时写入 Docker label。复用已有容器前必须核对 label、image 和挂载；不匹配时 fail closed，不能接管碰巧同名的容器。

### `app/services/codeagent_sandbox_paths.py`

新增 `SandboxMount`、`SandboxResolvedPath` 和 `SandboxMountTable`，集中管理：

| 虚拟根 | 能力 | 来源 |
| --- | --- | --- |
| `/mnt/user-data` | read/write/execute | binding 专属工作区 |
| `/mnt/skills` | read only | 显式配置的批准 Skills 目录；未配置时为空目录 |

路径解析规则：

- 接受规范虚拟绝对路径。
- 为兼容现有工具，旧相对路径规范化为 `/mnt/user-data/<relative>`。
- 拒绝 `..`、NUL、UNC、盘符、Windows 保留设备名、尾随空格/点、软链接和 junction 穿越。
- 敏感文件规则只定义一次，由 mount table 在解析时执行。
- 写操作必须命中 writable mount；`/mnt/skills` 写入返回 `sandbox_path_readonly`。
- 工具响应和 citation 一律返回规范虚拟路径。

现有 `WorkspaceBoundary` 的安全打开与 TOCTOU 防护可作为 mount table 的宿主实现细节继续复用，但 `SandboxToolExecutor` 不再直接调用或重复判断它。

### `app/services/codeagent_sandbox_transfer.py`

新增 provider 可复用的 `Base64ChunkWriter`：

1. 校验目标是 `/mnt/user-data` 下的已解析路径。
2. 在同目录创建不可预测临时文件。
3. 把原始 bytes 按 `CODEAGENT_SANDBOX_TRANSFER_CHUNK_BYTES` 分块。
4. 每块单独 base64 编码并解码追加到临时文件，确保单个 argv 小于限制。
5. 核对临时文件字节数与 SHA-256。
6. 使用原子 rename 替换目标。
7. 任一步失败都删除临时文件并保留原目标。

内部控制命令只使用 BusyBox 兼容形式：`base64 -d`、`mkdir -p`、`mv -f`、`rm -f`、`wc -c` 和 `sha256sum`。不使用 `base64 --decode`、`install --directory` 等 GNU-only flags。传输内容是 base64 字符集，文件路径来自已解析映射且作为独立 argv 传递，不拼接模型提供的 shell 文本。

Docker provider 的 `write_file` 通过这个 writer 写入容器内 `/mnt/user-data`。`apply_patch` 因此不再直接修改宿主文件。Local provider 使用相同的分块、校验和原子替换语义，但通过安全文件描述符实现。

## Binding 专属工作区

根任务首次 acquire 时，workspace allocator 在受控 pool 下创建 binding 专属目录，并从 `CODEAGENT_WORKSPACE_ROOT` 复制允许进入沙箱的项目快照。复制排除 `.git` 元数据、敏感文件、虚拟环境、缓存、构建产物和 `node_modules`。随后在专属目录创建本地 Git baseline，使 `git_diff` 在沙箱内部工作且不需要挂载宿主 `.git`。

父任务和所有后代共享该目录。不同 binding 使用不同目录，不能通过路径或容器挂载相互访问。空闲释放只删除 provider session/container，不删除 binding 工作区，因此稍后 fork 或恢复任务仍能看到之前修改。工作区仅在任务树显式删除或运维清理策略确认后删除；本次不会按容器 idle TTL 删除用户数据。

## 任务模型与 fork API

### 数据库

新增 Alembic revision `20260806_0007`：

- `codeagent_tasks.parent_task_id`：nullable self foreign key，`ON DELETE SET NULL`，带索引。
- `codeagent_tasks.sandbox_binding_id`：非空字符串，带索引。

迁移先以 nullable 形式增加 `sandbox_binding_id`，把所有历史任务回填为自身 `id`，再设为非空。新根任务 flush 得到 id 后令 `sandbox_binding_id = id`。fork 子任务复制父任务的 binding。

`parent_task_id` 表示直接父任务，完整 ancestry 通过逐级关系恢复；binding 是实际共享沙箱身份，不能由客户端覆盖。

### API

新增：

```text
POST /api/v1/code-agent/tasks/{parent_task_id}/fork
```

请求体：

```json
{
  "query": "检查并修复测试失败",
  "agent": "general",
  "context": {}
}
```

`agent` 省略时继承父任务 agent。子任务继承父任务的 session、requested_by、tenant、permission tags、runtime version 和 sandbox binding。服务端仍按当前用户角色校验目标 agent 权限，然后持久化并入队。

拒绝条件：父任务不存在、已软删除、owner 或 tenant 不匹配、当前用户 permission tags 与父任务不同、agent 无权限。API 不接受 `sandbox_binding_id`、宿主路径或 provider session id。公开任务响应增加 `parent_task_id`，不公开内部 provider session。

## 可信任务上下文传递

模型工具 schema 保持 closed schema，模型不能提交内部字段。`ToolPolicyGateway` 完成公开参数校验后，根据 ledger 中的 `task_id` 查询持久化任务，并注入保留字段 `__codeagent_execution_context`。字段包含 task、parent、binding 和 tenant；模型原始参数中出现该字段会在 schema 校验阶段被拒绝。

MCP server 在公共 handler 分发前提取并删除保留字段：

- sandbox 工具缺少合法 context 时 fail closed。
- context 不进入 `MCPToolResult.payload`、Ledger arguments、Audit input summary 或模型 Observation。
- 非 sandbox 工具不会接收该 context。
- sandbox executor 只接收解析后的 `SandboxExecutionContext`，不能从普通工具 payload 读取 binding。

本地 MCP stdio server 是应用内部边界，不暴露远程入口；任务身份以 Gateway 的数据库查询结果为准，而不是 `ToolCallRequest.context` 中可变的调用方副本。

## Lazy acquire、并发和释放

`SandboxLeaseManager` 的 acquire 流程：

1. 以 binding 取得 registry lock。
2. 命中健康 session 时更新 last-used 并复用。
3. 未命中时只允许一个线程调用 provider acquire；其他线程等待同一结果。
4. acquire 成功后发布完整 state；失败不缓存半初始化 session。
5. 工具调用持有 binding 专属可重入锁，确保父子任务共享工作区时写入和命令顺序确定。

daemon reaper 定期检查空闲 lease。超过 `CODEAGENT_SANDBOX_IDLE_TTL_SECONDS` 后调用 provider release 并移除 session cache。release 失败记录审计/日志，但 registry 仍丢弃不可信 session；下次调用重新 acquire。进程关闭时 best-effort release，不删除 binding 工作区。

## 工具层变化

`SandboxToolExecutor` 改为接收 `SandboxLeaseManager`，每次调用同时接收 `SandboxExecutionContext`。工具不再持有 `backend`、`readonly_backend` 或 `WorkspaceBoundary`，也不读取 provider 名称。

- `read_file`：通过 lease 读取虚拟路径。
- `apply_patch`：通过 lease bounded read，完成唯一匹配校验，再通过 provider 原子写入。
- `git_diff`：在 lease 中执行固定 Git argv，safe.directory 使用 `/mnt/user-data`。
- `run_test`：在 `/mnt/user-data` 执行固定 pytest argv。
- `run_build`：在 `/mnt/user-data` 或其 `frontend/console` 子目录执行固定 profile。

Python/npm 命令由 provider capability 提供，工具层不再通过 `backend.mode` 判断。Local provider 返回当前解释器与 Windows `npm.cmd`，Docker provider 返回容器内 `python` 与 `npm`。

## 分级输出截断

### 命令输出

Provider 对 stdout/stderr 使用中间截断。总输出超过 `CODEAGENT_SANDBOX_MAX_OUTPUT_BYTES` 时：

- 保留预算约 60% 的开头和 40% 的结尾。
- 中间插入包含省略字节数和 SHA-256 的 marker。
- 返回 `output_truncated=true`、`truncation_mode="middle"`、`original_output_bytes` 和 `output_sha256`。
- stdout/stderr 的原始顺序信息保留在各自字段；最终预算按确定性规则分配。
- stdout/stderr pipe 由独立 drain 线程持续读取，只保留固定大小的 head/tail 并流式统计字节与 SHA-256；超过硬捕获上限后 reader 停止放行、provider 终止进程，Docker provider 随即重启容器并返回 `sandbox_output_limit`。

这使测试启动信息和最终失败摘要同时可见。

### `read_file`

`read_file` 从请求的 `line_start` 开始读取，达到行数或字节预算后停止，不为了尾部内容丢弃开头。截断时返回：

- `content_truncated=true`
- `truncation_mode="head"`
- `original_file_bytes`
- `content_sha256`
- `next_line_start`
- `line_truncated`（单行本身超过字节预算时为 `true`，continuation 前进到下一行，避免分页循环）

调用方可用 `next_line_start` 继续读取。敏感文件和超出映射的路径仍在读取前被阻止。
多行共同耗尽页面预算时，下一整行不会返回残缺前缀，也不会被跳过；`next_line_start` 指向该行。只有单行本身超过完整页面预算时才设置 `line_truncated` 并前进到下一行。

### 最终边界

现有 MCP result bound 和 Agent Observation bound 保留，作为序列化后的最终保险。正常情况下，上游 provider/read_file 已先做语义化截断，最终边界不再是唯一裁剪点。

## 稳定错误语义

新增或明确以下错误码：

- `sandbox_acquire_failed`
- `sandbox_transport_failed`
- `sandbox_release_failed`
- `sandbox_path_readonly`
- `sandbox_context_missing`
- `sandbox_context_invalid`

现有 `sandbox_sensitive_path`、`sandbox_path_blocked`、`sandbox_patch_conflict`、`sandbox_timeout`、`sandbox_command_failed`、`sandbox_write_disabled` 和 `sandbox_execution_disabled` 保持兼容。

确定性配置、路径、权限和 patch 冲突继续被 Runtime 视为不可重试；provider acquire/transport 的暂时性失败作为可恢复 Observation 返回模型，但受 Agent 总轮次和 deadline 约束。

## 配置

保留现有 sandbox 配置，并新增：

```text
CODEAGENT_SANDBOX_IDLE_TTL_SECONDS=300
CODEAGENT_SANDBOX_TRANSFER_CHUNK_BYTES=16384
CODEAGENT_SANDBOX_SKILLS_ROOT=
CODEAGENT_SANDBOX_WORKSPACE_POOL_ROOT=.codeagent-sandboxes
```

规则：

- chunk bytes 设置合理上下限，且 base64 后必须低于现有单 argv 上限。
- Skills root 为空时创建受控空目录并只读映射；显式路径必须存在、是普通目录且不穿越 reparse point。
- workspace pool 不能位于 `/mnt/skills` 来源之内，也不能是 repository root 本身。
- 生产 mutation/execution 仍要求 Docker provider 和 isolated workspace。
- `.codeagent-sandboxes/` 加入 `.gitignore`，绝不进入 Git 提交。

Compose、`.env.example`、README 和 runbook 同步记录新增变量与虚拟路径。

## 测试策略

### Provider 契约

- fake provider 证明工具只依赖 lease/provider 契约。
- local 与 Docker provider 的 acquire/execute/read/write/release 行为符合共同 contract。
- 未知 backend fail closed。
- Docker create/exec 参数保留所有安全限制和两张 mount。

### 路径与传输

- `/mnt/user-data` 可读写，`/mnt/skills` 只读。
- 相对路径兼容映射；absolute host、UNC、盘符、`..`、NUL、symlink/junction 和敏感文件被拒绝。
- 多块 payload 的每个 argv 小于上限，使用 `base64 -d` 而非 GNU-only flags。
- chunk 中途失败、digest 不匹配和 rename 失败均不改变原文件。

### Lease 与任务树

- 构造 executor 不 acquire。
- 第一次工具调用只 acquire 一次；相同 binding 复用。
- 父子任务共享 binding、工作区和锁。
- 不同 binding 使用不同工作区与 session。
- 并发首次调用只创建一个 session。
- idle reaper release session，但后续 reacquire 仍看到已有文件。

### API、持久化与可信上下文

- 历史任务迁移后 binding 等于自身 id。
- root task 自动绑定自身，fork child 继承 parent binding 和安全属性。
- fork 跨 owner/tenant、tag 不一致、删除父任务和无权限 agent 被拒绝。
- Gateway 只从数据库任务注入 context；模型伪造保留字段失败。
- MCP handler 不把内部 context 泄露进结果、Ledger 或审计摘要。

### 截断

- 命令输出同时保留已知 head 和 tail，marker 位于中间，摘要与原始 payload digest 一致。
- `read_file` 只保留请求起点后的前缀，并返回正确 `next_line_start`。
- MCP/Observation 最终上限继续通过现有测试。

### 回归与在线验证

- 运行 sandbox、workspace、Gateway、MCP、API、Worker 和迁移相关测试。
- 运行完整 `python -m pytest -q`。
- 运行 `git diff --check`。
- Docker 可用时构建 `Dockerfile.sandbox`，并以真实容器验证 acquire 复用、读写、测试、mount 权限和 idle release。
- Docker 不可用时明确报告真实容器验证缺失，不能用 recording runner 测试替代在线证明。

## 兼容与发布

- `CODEAGENT_SANDBOX_BACKEND=local|docker` 的配置名称保持不变，含义改为 provider 注册名。
- 旧相对文件路径继续工作，但响应统一显示虚拟路径。
- MCP 对外工具名称、风险级别和 closed schema 保持稳定。
- 数据库迁移必须在新 Worker/API 启动前完成。
- 修改在 `codex/sandbox-provider` 分支完成并推送 GitHub，不把用户未跟踪的 `docs/ai-application-engineer-interview-bank.md` 纳入提交，也不直接改写 `main`。

## 验收标准

1. 工具层不存在 Docker/local mode 分支，也不直接依赖 `WorkspaceBoundary`。
2. 根任务与 fork 后代在数据库中共享同一 binding，真实调用复用同一 provider session。
3. 不同 binding 的工作区和 session 隔离。
4. `/mnt/skills` 在工具逻辑和真实 Docker mount 两层均不可写。
5. 大文件写入经过多个 bounded base64 chunk，失败保持原文件。
6. 命令中间截断和文件头部截断都有结构化元数据与测试。
7. 现有治理链、完整测试和可用环境下的 Docker 验证通过。
8. 分支提交推送成功，最终报告 commit、远端分支和验证证据。
