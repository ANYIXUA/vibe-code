# 本地 CodeAgent CLI

`run` 在 Git 工作树中直接读取和编辑代码；`extract` 批量解压普通文件夹中的 ZIP。两者均无需启动 API、Redis、PostgreSQL、Worker 或 MCP 服务。每条命令前台执行一次任务，运行状态只保存在当前进程。

## 批量解压文件夹

安装后直接执行，不需要 Git 仓库或模型配置：

```powershell
codeagent extract "D:/下载/待解压"
```

例如该目录有 `资料.zip` 和 `图片.zip`，分别解压到 `D:/下载/待解压/资料/`、`D:/下载/待解压/图片/`。保留原包，已存在的同名目标直接跳过，不覆盖已有内容。只扫描指定目录这一层，不递归处理子目录或刚解出的压缩包。

目前支持 ZIP（包括 `.ZIP`）；RAR、7z、tar 等会报告不支持。加密包或损坏包报告失败，随后继续处理其他包。逐包输出成功、跳过或失败，失败包的临时文件会清理。Ctrl+C 保留此前成功的包并停止后续处理。

解压条目必须位于各自输出目录内，不允许链接、特殊文件或冲突路径。每个包最多 10,000 个条目、展开总量最多 10 GiB。全部成功或仅跳过已有目标返回 `0`，有失败/不支持返回 `1`，无效目录返回 `2`，中断返回 `130`。没有压缩包时明确提示并返回 `0`。

批量解压的实现与测试记录见 [实施记录](../005-local-archive-extraction/plan.md)。下面的模型配置仅适用于 `run`。

## 安装和模型配置

需要 Python 3.11+ 和 Git。建议使用独立虚拟环境，从本项目根目录安装：

```powershell
python -m pip install .
codeagent --help
```

CLI 使用用户环境变量配置兼容现有模型网关的接口。不会自动加载当前仓库的 `.env`，也不需要配置数据库或服务端登录。

```powershell
$env:MODEL_API_KEY = "你的模型密钥"
$env:MODEL_BASE_URL = "https://你的模型服务地址/v1"
$env:MODEL_CHAT_MODEL = "你的模型名称"
codeagent run "把配置加载失败时的错误信息写清楚" --workspace D:/projects/example
codeagent run "解释任务取消的调用链" --workspace D:/projects/example --read-only
```

也支持既有的 `QWEN_API_KEY`、`QWEN_BASE_URL`、`QWEN_MODEL` 配置。远端模型仍需要网络连接，读取到的必要源码片段会经既有脱敏和上下文预算处理后发送到配置的模型接口。没有有效模型配置时返回退出码 `2`，不会编辑文件。

## 授权测试

在交互终端中，模型提出的测试命令会显示完整 argv，由用户输入 `yes` 批准。非交互运行必须通过 `--allow-tests` 预先授权。创建 UTF-8 JSON 文件，例如：

```json
[["python", "-m", "pytest", "tests/test_config.py", "-q"]]
```

```powershell
codeagent run "修改配置加载逻辑，然后运行 python -m pytest tests/test_config.py -q" --workspace D:/projects/example --allow-tests D:/configs/allowed-tests.json
```

授权匹配完整参数数组；增减参数会成为另一条命令。程序在选中的仓库目录执行，不使用 shell 拼接，不支持 `.cmd`、`.bat`、PowerShell 或 shell 包装命令。测试程序拥有当前用户的系统权限，文件工具的目录限制不是测试进程的操作系统沙盒。只读模式会拒绝文件写入和所有项目命令。

只请求改码时允许交付并明确注明“测试未运行”。要求运行测试的任务必须有实际检查记录；旧测试结果不能证明后续补丁通过。

## 改动和结果

- 默认从当前目录定位 Git 工作树，也支持子目录和 Git worktree；`--workspace` 可明确选择其他工作树。
- 保留已有暂存、未暂存和未跟踪内容。替换必须基于已读取文件的 SHA-256，目标变化时报告冲突；新建不覆盖已有文件。支持 UTF-8 文本和原有换行，新建文件的父目录必须已存在。
- `git_diff` 工具展示本轮写入前后的差异，不把用户原有改动算成本轮成果。不会自动提交或推送。
- stdout 输出一次最终报告；stderr 输出所选工作树、模式和进度。报告列出实际文件、版本、检查状态和停止原因。重定向输出为 UTF-8。
- Ctrl+C 停止后续执行，保留已写入文件并报告。检查进程通过 Windows Job Object 或 POSIX 进程组清理；自行脱离进程组或宿主禁止 Job Object 的情形受操作系统能力限制。

退出码：`0` 完成交付，`1` 失败或部分交付，`2` 启动预检错误，`130` 用户中断。可使用既有 `CODEAGENT_MAX_AGENT_TURNS`、`CODEAGENT_AGENT_DEADLINE_SECONDS`、`MODEL_TASK_TOKEN_BUDGET`、`MODEL_TASK_COST_BUDGET` 配置单次运行预算；金额预算还需要有效的 `MODEL_PRICE_CATALOG`。

## 复现安装验收

构建 wheel 并安装到干净虚拟环境，然后从源码目录之外执行：

```powershell
python -m pip wheel . --no-deps --wheel-dir dist
# 将 dist 中的 wheel 安装到另一个虚拟环境。
codeagent --help
python D:/AgentAIProgect/vibe-code-gold-02/scripts/verify_local_cli_install.py
```

验收脚本调用已安装的入口和真实模型网关，用脚本化传输替代外部模型，完成临时仓库的读取、修改、差异和检查；它会断言模块来自 `site-packages`，并阻止访问服务端工厂。实际模型联调须另行配置凭据，不能由这项测试替代。实测记录见 [acceptance.md](acceptance.md)。
