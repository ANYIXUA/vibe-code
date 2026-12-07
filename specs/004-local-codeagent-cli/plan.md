# CodeAgent 本地仓库 CLI 实施方案

实施按 [任务清单](tasks.md) 的依赖顺序推进，需求与验收口径见 [规格](spec.md)。

## 运行结构

```text
codeagent run
  → 参数、Git 工作树和模型配置预检
  → AgentRuntime 同步运行
      → 现有模型调用协议 + 进程内预算
      → 本地工具网关 + 本轮执行记录
      → 现有证据与收尾校验
  → 终态报告和退出码
```

在现有 Python 仓库内新增可安装的 CLI 入口。复用 `AgentRuntime` 的决策循环和校验机制，通过显式依赖注入接入本地生命周期、工具授权和模型计量。现有服务端继续使用原有装配及持久化实现。CLI 的启动模块独立于应用工厂和 Worker，状态仅保留在本次运行的内存中。

## 文件与职责

| 位置 | 实施内容 |
| --- | --- |
| `pyproject.toml`、`app/cli/codeagent.py` | 注册 `codeagent = app.cli.codeagent:main`，验证安装产物包含既有模块和所需静态资源。入口解析参数、预检、调用运行时并报告结果。 |
| `app/services/codeagent_agent_runtime.py`、`app/services/codeagent_local_runtime.py` | 为当前决策循环提取服务端生命周期与本地组件的接入点。保留共享决策、上下文预算和收尾校验，本地实现提供任务标识、证据记录、进度和取消状态。 |
| `app/services/model_gateway.py`、`app/services/codeagent_local_model.py` | 为模型网关注入计量实现。保留服务端 `ModelAccounting` 默认行为，本地实现在内存中记录调用和预算。 |
| `app/services/codeagent_local_tools.py`、`app/services/codeagent_workspace.py` | 提供本地工具目录和调用入口，使用 `WorkspaceBoundary` 校验路径。复用现有文本窗口、脱敏和限长，按需扩展受版本保护的写入。 |
| `app/services/codeagent_local_checks.py` | 管理测试命令授权、参数校验、子进程生命周期以及有界输出。 |
| `app/services/codeagent_loop_budget.py`、`app/services/codeagent_verifier.py`、`app/services/codeagent_tool_claims.py` | 注入可信的本地证据契约和本地补丁检查要求，服务端默认规则保持原样。 |
| `tests/test_codeagent_local_*.py` | 验证本地组件、安装入口、真实工作树和完整运行流程。 |
| `scripts/verify_local_cli_install.py` | 从源码目录之外验证已安装入口、共享模型网关和脚本化提供方的完整流程。 |

## CLI 和运行时接口

- `main(argv: Sequence[str] | None = None) -> int` 暴露 `run QUERY [--workspace PATH] [--read-only]`。首版建议另加 `--allow-tests PATH`，由用户显式指定 UTF-8 JSON 文件，内容为允许执行的 argv 数组列表，例如 `[["python", "-m", "pytest", "tests/test_paging.py"]]`。空参数、无效配置和无效工作树统一返回 `2`。
- `resolve_workspace(start: Path) -> Path` 使用 Git 确定非 bare 工作树的绝对根路径。以启动时的当前目录或 `--workspace` 为输入，避免继承 Git 仓库定位环境变量造成工作树错选。后续模型输入中的路径相对于该根目录。
- 本地装配为每次运行创建 `AgentRunRequest` 和本地适配器，消费 `AgentRuntime.run(request)` 的事件。CLI 通过既有 `AgentEvent` 和终态字段获取进度及报告，运行时通过显式依赖获得本地取消状态和工具目录。
- 本地工具网关实现 `execute(request: ToolCallRequest) -> ToolObservation`，只注册本地承诺的工具。模型网关允许注入与 `ModelAccounting.reserve/settle` 契约兼容的本地计量，超限时在新请求发出前拒绝。

## 工具契约

| 工具 | 入参或行为 | 执行证据 |
| --- | --- | --- |
| `list_repository_files`、`grep_search_pattern`、`view_source_code` | 使用已选根目录、相对路径和有界返回。读取结果记录实际行号、截断和文件版本。 | 本地相对路径、可见行或条目、文件哈希。 |
| `apply_patch` | 显式区分文本新建和局部替换。新建要求目标不存在，替换要求已有读取证据、相同文件版本且匹配片段唯一。失败不覆盖目标文件。 | `changed_files`、写入前后哈希、变更序号。成功事实在工具返回前写入本轮记录。 |
| `git_diff` | 对本轮读取或写入的路径取差异，变更报告以本轮记录的写入前后内容为准。按预算返回脱敏差异。 | 覆盖路径、对应变更序号和截断状态。 |
| `run_test` | 参数采用 `argv: list[str]`。只读模式禁止执行，写入模式按用户预授权列表或交互审批核对完整 argv，以仓库为工作目录并直接启动子进程。 | 实际参数、返回码、超时或截断状态、执行时的变更序号。 |

首版读写保留文本编码与换行方式。写入前重验路径和文件版本，复用原子替换能力。新建必须使用不覆盖已有文件的发布语义。已有暂存区、未触及的工作树内容和未跟踪文件保持原样。Git 查询限于本地，查看差异时关闭外部 diff 与 textconv。

## 运行与终态

模型请求、工具执行和预算检查共享本次运行的绝对截止时间。沿用现有单任务预算语义，仓库变更后的测试成功声明必须有更新的执行证据。用户只请求代码改动、且没有声称已运行测试时，可以按实际完成状态交付改动并注明测试未运行。

改动发生后遇到异常、中断或部分失败，CLI 使用本轮写入记录生成终态，列出实际路径、失败或未执行的操作、检查状态与停止原因。退出码沿用规格中的 `0`、`1`、`2`、`130`。标准输出只承载一次最终报告，模型草稿和工具正文不作为进度输出。

## 回归重点

- 在含中文与空格的路径中安装并运行，从工作树子目录定位到相同根目录。
- 普通仓库、独立 Git worktree 和外部目录分别验证定位。模型输出的路径不能改变工作区。
- 文件读取后发生变化、补丁范围不唯一或新建目标已出现时，保留当前文件并返回冲突。
- 测试 argv 出现空格、特殊字符、参数变体或非交互终端时，仍只执行匹配授权的完整 argv，超时及取消后回收子进程。
- 在文件写入与最终答复之间注入错误或取消，检查报告与工作树一致。
- 验证服务端原有任务、模型计量、工具授权、上下文和收尾的行为。
