# CodeAgent 本地仓库 CLI 实施任务

按依赖逐项完成。每项先运行新增用例确认能捕获缺失行为，再实现并重跑对应测试。T01 至 T06 已实现；T07 的安装和平台检查已通过，实际模型联调因缺少凭据待验证。实测证据见 [验收记录](acceptance.md)。接口与默认行为见 [实施方案](plan.md)，验收条件见 [规格](spec.md)。

| 任务 | 依赖 | 交付和验证 | 规格场景 |
| --- | --- | --- | --- |
| T01 入口与工作树预检 | 无 | 注册 `codeagent`，实现参数和工作树定位。覆盖中文或带空格的路径、Git worktree、子目录、显式选择以及 bare 仓库拒绝。 | AC-02、AC-09 |
| T02 模型装配与进程内计量 | T01 | 加载模型配置，通过现有网关接入进程内预算。证明配置错误时未调用模型，预算耗尽时未发送下一个请求，服务端仍走现有计量。 | AC-01、AC-09 |
| T03 本地读取与工具授权 | T01 | 实现限长的列表、搜索、行读取。验证只读模式拒绝写入和项目命令，越界、敏感路径与链接均不能进入工具结果。 | AC-02、AC-04、AC-10 |
| T04 版本检查、补丁和本轮差异 | T03 | 支持文本新建和局部替换。检查原始版本，保留既有编辑和暂存区，记录成功写入与本轮差异。 | AC-03、AC-05、AC-08 |
| T05 测试授权与子进程回收 | T03 | 校验 argv、授权范围、超时、输出与中断。覆盖参数变体、非交互拒绝和超时后的进程回收。 | AC-04、AC-06、AC-08 |
| T06 接入共享运行循环并交付终态 | T02、T04、T05 | 前台完成读取、编辑、验证和退出。检查无证据的成功声明、上下文裁剪后的引用、部分写入和 Ctrl+C。 | AC-01、AC-07、AC-08、AC-10 |
| T07 安装、平台与实际模型验收 | T06 | 用安装产物从外部目录运行。在 Windows、Linux 测试工作树复现主要场景，用实际配置的模型完成一次编辑。回归现有服务端。 | AC-01 至 AC-10 |

## 验证步骤

### T01 入口与工作树预检

- [x] 在 `tests/test_codeagent_local_cli.py` 写测试，通过 `main(argv)` 断言预检错误退出为 `2`。从两个临时工作树分别通过子目录和 `--workspace` 验证根目录，覆盖无效目录、bare 仓库及带空格路径。
- [x] 在 `app/cli/codeagent.py` 实现 `main` 和工作树解析，在 `pyproject.toml` 声明入口。运行 `python -m pytest tests/test_codeagent_local_cli.py -q`，确认预检测试通过。

### T02 模型装配与进程内计量

- [x] 在 `tests/test_codeagent_local_model.py` 使用模拟模型传输分别验证配置错误、成功结算、失败结算、预算耗尽和截止时间。让任何数据库、Redis 或 MCP 连接尝试触发测试失败。
- [x] 实现本地模型配置和计量，将计量注入生产模型网关的同一调用路径。运行 `python -m pytest tests/test_codeagent_local_model.py tests/test_model_gateway.py -q`。

### T03 本地读取与工具授权

- [x] 在 `tests/test_codeagent_local_tools.py` 断言三个读取工具统一按指定根目录解析路径。覆盖敏感路径、越界、链接、二进制文件和分段结果，并断言只读模式的应用补丁和运行测试请求被拒绝。
- [x] 实现本地工具目录和网关，接入共享的路径检查、脱敏和输出限制。运行 `python -m pytest tests/test_codeagent_local_tools.py tests/test_codeagent_workspace_security.py -q`。

### T04 版本检查、补丁和本轮差异

- [x] 在同一测试文件创建包含已暂存、未暂存和未跟踪内容的工作树。核对本轮差异只包含本轮写入，Git index 内容与执行前一致。覆盖旧哈希、匹配为空或重复、新建冲突、第二个文件写入失败以及 CRLF 保留。
- [x] 接入受保护的写入原语，记录每次成功写入的路径、哈希与变更序号。运行 `python -m pytest tests/test_codeagent_local_tools.py tests/test_codeagent_workspace_security.py -q`。

### T05 测试授权与子进程回收

- [x] 在 `tests/test_codeagent_local_checks.py` 用测试子进程断言工作目录、实际 argv、退出码和有界输出。覆盖相同命令的不同参数、非交互授权、用户拒绝、超时和取消。对 Windows 和 Linux 分别验证可回收的进程范围。
- [x] 新增本地测试执行器，经工具网关调用。运行 `python -m pytest tests/test_codeagent_local_checks.py -q`。

### T06 接入共享运行循环并交付终态

- [x] 在 `tests/test_codeagent_local_runtime.py` 用脚本模型跑通一次读取、修改、差异和检查。覆盖裁剪后不可见的引用、未执行却宣称测试通过、测试后再次改动、部分失败、用户中断和预算耗尽。对照工作树断言文件实况、stdout、stderr 及退出码。
- [x] 完成本地生命周期装配，接入既有验证器并生成报告。运行 `python -m pytest tests/test_codeagent_local_runtime.py tests/test_codeagent_local_cli.py tests/test_codeagent_context_builder.py tests/test_codeagent_verifier.py -q`。

### T07 安装、平台与实际模型验收

- [x] 构建并安装到干净虚拟环境，从源码目录之外运行 `codeagent --help` 和测试仓库的 `codeagent run`，核实入口、模块和静态资源均能加载。
- [x] 在 Windows 和 Linux 分别运行本地 CLI 测试。用专用 PostgreSQL 测试库运行现有 AgentRuntime、工具网关、模型网关和任务入口相关测试。
- [ ] 在临时工作树用实际模型执行一个小改动与授权测试，保存所选工作树、改动路径、本轮差异、检查结果和退出码。逐项记录 AC-01 至 AC-10 的实测结果或具体环境阻塞。
