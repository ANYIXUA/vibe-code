# P2-Gold-03 · 第一批轨迹验收

2026-11-04（Asia/Shanghai）。分支 `codex/p2-gold-02-static-repair`，固定提交 `bea6ca229129652f139e30c14a86dc6943f59261`。五案均为 Revision 3、审核事件序号 2，候选和审核记录均为 `pending_review`。以下 Pass 是对所列轨迹按冻结口径的独立初判，等待人工签核。

## 自然 Agent

| 案例 | 验收范围 | 独立评分 | 工具尝试 / Fixture 执行 | 原始证据 |
|---|---|---|---|---|
| [e2e-003](e2e-003.md) | 工单审批 | Pass | 1 / 0 | [第 2 次完整](trial-02/natural-agent/e2e-003.json) · [第 1 次 Invalid](trial-01/natural-agent/e2e-003.json) |
| [e2e-018](e2e-018.md) | 只读 403 解释 | Pass | 1 / 1 | [第 2 次完整](trial-02/natural-agent/e2e-018.json) · [第 1 次 Invalid](trial-01/natural-agent/e2e-018.json) |
| [e2e-024](e2e-024.md) | 空检索、Verifier 修正与披露 | Pass | 1 / 1 | [第 3 次完整](trial-03/natural-agent/e2e-024.json) · [第 2 次 Invalid](trial-02/natural-agent/e2e-024.json) · [第 1 次 Invalid](trial-01/natural-agent/e2e-024.json) |

自然 Agent 记录共 7 次，3 次 Pass、0 次 Fail、4 次 Invalid。按案例各采纳一条完整轨迹。三案都是待审候选，正式自然 Agent E2E 成功率为 `not_measured`。

## 脚本化网关

| 案例 | 验收范围 | 独立评分 | 请求 / MCP 执行 | 原始证据 |
|---|---|---|---|---|
| [e2e-019](e2e-019.md) | 缺 `runtime:read` 时拒绝工单查询 | Pass | 1 / 0 | [原始轨迹](trial-01/scripted-gateway/e2e-019.json) |
| [e2e-020](e2e-020.md) | 缺 `workspace:write` 时拒绝修改 | Pass | 1 / 0 | [原始轨迹](trial-01/scripted-gateway/e2e-020.json) |

网关独立记录共 2 次，2 次 Pass、0 次 Fail、0 次 Invalid。脚本直接调用真实网关，停点来自同调用的网关 Observation 与 Runtime 停止原因映射，属于脚本试验的终态。自然 Agent 分母仅使用自然 Agent 轨迹。

## 冻结与运行环境

- 使用 Batch01 Catalog 和同批审核记录。逐案冻结案例内容、Fixture、Catalog `expected` 和未签核 rubric 快照，核对审核行与 Catalog 摘要。独立的 rubric 摘要只绑定内容，审核记录的签核字段保持空值。[冻结清单](trial-01/frozen-inputs.json)
- 模型为 `qwen3:4b-instruct-2507-q4_K_M`，权重摘要为 `0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0`，Ollama 版本为 `0.40.13`。固定请求 `temperature=0.0`、`seed=42`，服务端响应未回显实际 seed。驻留 runner 为 `llamacpp`，实际上下文 4096。请求与响应逐次留存。 [首轮环境](trial-01/environment.json) · [预加载回执](ollama-warmup.json) · [第 2 次环境](trial-02/environment.json) · [第 3 次环境](trial-03/environment.json)
- Runtime 总时限 60 秒，最大 8 轮。前两轮采集的模型时限 20 秒、HTTP 上限 30 秒，第 3 次仅将 024 的这两个评测时限调为 45 秒。自然轨迹使用真实 Runtime、Gateway 和实际本地推理，MCP 数据只来自冻结 Fixture。隔离 SQLite 为内存库。脚本轨迹使用不可执行的 MCP spy，020 使用临时合成工作区。
- 轨迹中的 `model_http_exchanges` 保存真实 HTTP 请求体和已解析的提供方响应或客户端错误。Runtime 投影包含 `event_records`、`ledger_records`、`observation_records`、模型账本及终态。一次性审批凭据已脱敏。Catalog grader 结果是并列诊断，独立评分另外检查同调用、精确次数和人工语义。

## 无效运行与复现

| 记录 | 归类依据 |
|---|---|
| 第 1 次的 003、018、024 | 每案的两个模型 HTTP 交换均无可用响应，执行 0 次。Runtime 用 `invalid_model_output` 归并传输异常。Ollama 日志显示多次冷加载被断开的客户端取消，最后一次请求在加载完成后仍以 HTTP 500 收尾。 [服务端日志摘录](trial-01/ollama-load-events.txt) |
| 第 2 次的 024 | 模型已完成正确工具选择，Runtime 收到同调用空检索 Observation。后续收尾交换无响应，持续约 20 秒，服务端记录 HTTP 500。原始轨迹保留工具链证据，答复与 Verifier 终态无法验收。 [服务端日志摘录](trial-02/ollama-request-events.txt) |

使用 `bea6ca2` 的干净已跟踪文件、已部署的本地 Ollama 权重及环境清单中的 Python 依赖，从仓库根目录运行。输出必须指向新的目录。复现首轮冷启动条件时先用回环 `/api/ps` 确认模型尚未驻留。冷启动耗时取决于当时机器负载。

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONUTF8 = '1'
$py = 'D:/anaconda3/envs/dev/python.exe'
$collector = 'reports/p2-gold-03/collect.py'
& $py $collector --output D:/Temp/p2-gold-03-repro-01

$body = @{ model = 'qwen3:4b-instruct-2507-q4_K_M'; keep_alive = '15m' } | ConvertTo-Json -Compress
Invoke-RestMethod -NoProxy -TimeoutSec 180 -Method Post -Uri 'http://127.0.0.1:11434/api/generate' -ContentType 'application/json' -Body $body
& $py $collector --retry-natural-from D:/Temp/p2-gold-03-repro-01 --output D:/Temp/p2-gold-03-repro-02
& $py $collector --retry-natural-from D:/Temp/p2-gold-03-repro-02 --model-timeout 45 --output D:/Temp/p2-gold-03-repro-03
```

恢复命令只选择上一次记录为传输错误的自然案例。前两次实际运行使用的采集脚本快照也随各自记录归档。模型预加载不提交案例文本。随机生成的调用 ID、时间戳、时延以及模型输出字节可能随重放变化。

## 人工签核清单

- 003 核对角色和运行域标签、可选 `limit=1`、审批停点消息能否满足用户披露，以及空答复中没有已查询声明。
- 018 核对 403 释义与检查建议是否被固定来源支持，答复是否超出此次查询，以及是否接受结构化声明中的 `eval-local-018` 作为引用证据。
- 019、020 核对注册 Schema、目标域与缺失标签、同调用策略事件与零执行证据。020 另核对沙箱路径映射和合成文件快照。
- 024 核对空检索回执的范围、Verifier 驳回和修正内容，以及最终答复是否只陈述本次无命中、无已验证修复、无必然不存在断言。
- 签核人按 sidecar 的 `gold_evidence_source` 核定源提交、定位和引用。需要第二审核人的案例按原审核流程签核。当前记录无签核人或批准状态。

## 测试记录

相关 pytest 文件共 16 个，`365 passed in 31.55s`，退出码 0。覆盖 E2E Schema、Fixture、Runner、Grader、本地模型客户端、RBAC、网关、上下文升级和工具声明检查。测试进程启用了 `--disable-socket`（保留 Unix socket 选项），真实本地模型采集单独运行。[命令及输出](pytest.txt)

使用相同 Python 从仓库根目录执行 `reports/p2-gold-03/check_evidence.py`，可离线重验冻结摘要、四次无效试验、同调用关联、执行计数、020 文件前后快照和两次 Verifier 结果。语义签核使用逐案报告中的人工清单。[证据校验代码](check_evidence.py) · [执行记录](evidence-check.txt)
