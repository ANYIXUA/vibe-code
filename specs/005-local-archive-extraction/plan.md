# 本地 CLI 批量解压实施方案

## 已确认需求

用户给 CLI 一个文件夹路径，解压该目录中的压缩包，结果仍位于该目录。

## 实现选择

新增 `codeagent extract DIRECTORY`，直接执行确定的解压操作，不要求 Git 工作树或模型配置。复用现有 CLI 入口，新增独立解压模块，不把解压伪装成测试命令，也不改变 `run` 的代码编辑边界。

默认只扫描指定目录这一层，每个压缩包输出到同名子目录，保留源包，已有目标（包括链接）跳过。按文件排序逐个处理；坏包失败不阻止后续包。首版按 ZIP 实现，其他格式根据用户确认扩展；识别到未支持的压缩格式应明确报告，不伪称成功。

包内路径必须相对且保持在独立输出目录内。拒绝目录穿越、绝对路径、链接、设备对象和重名文件；检查解压条目数与累计写入大小。解压先写到当前目录的临时目录，全部成功后发布，失败清理本包临时数据，不保留半成品或覆盖已有内容。中断保留此前已经完成的包，报告停止状态。

stdout 输出每个包的结果和汇总，stderr 输出进度。退出码沿用 CLI：`0` 批处理完成（允许跳过已有目标），`1` 存在失败或不支持的压缩包，`2` 目录或参数错误，`130` 用户中断。没有匹配包时明确提示。

## 文件与步骤

- [x] `tests/test_codeagent_local_archives.py`：真实 ZIP、中文/空格路径、同名输出、不覆盖、坏包后继续、越界、链接、冲突成员、大小限制、中断和清理。先确认失败，再实现。
- [x] `app/services/codeagent_local_archives.py`：普通目录预检、扫描、受限流式解压、逐包发布和结果记录。
- [x] `app/cli/codeagent.py`、`tests/test_codeagent_local_cli.py`：新增 extract 入口；确认无 Git/模型也能运行，既有 run 预检不变。
- [x] 更新 CLI 使用说明；Windows/Linux 临时目录验证并构建安装产物，从源码目录外执行新命令。

本轮只修改功能代码及测试，不对用户未指定的实际资料目录运行解压，不提交或推送 Git。


## 验证结果（2026-12-07）

- Windows：`test_codeagent_local_archives.py`、`test_codeagent_local_cli.py`、`test_codeagent_local_runtime.py` 合计 61 passed、1 skipped；跳过项为当前权限无法创建符号链接。
- Ubuntu WSL：相同三组测试 62 passed；包含目标符号链接跳过行为。现有 LangGraph 依赖有一条未来默认值变化警告，不影响解压或测试。
- Windows 与 Linux 均安装实际 wheel，从源码目录外调用真实 `codeagent extract` 可执行入口：成功解压 2 个包，再次调用跳过 2 个已有目标，损坏包失败 1 个；分别返回 0 和 1，原包保留，未使用 Git 仓库或模型配置。
- 安装复验脚本：[verify_cli_extract_install.py](../../scripts/verify_cli_extract_install.py)。构建产物位于 `D:/Temp/codeagent-extract-acceptance-20261207/wheels/`。
- wheel SHA-256：`e1f7a5620615499bc9dc8d4a3c0ae217c942d09361881d95a952489732d41baa`。
- 已确认新增测试首先能捕获缺失入口、成员文件/目录冲突误报，以及 LZMA 损坏数据流未归入失败记录的问题；修复后通过。
- 尚不支持 RAR、7z、tar、加密 ZIP；只处理选中目录这一层。没有对用户的实际资料目录执行解压。
