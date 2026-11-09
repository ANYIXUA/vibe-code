# P2-Gold-08 环境核对

对照 [P2-Gold-06 Pilot](../p2-gold-06/pilot-01/environment.json)。两次本地服务会话均通过预检及逐案驻留检查，使用同一基线。所有 20 案的实际模型 HTTP 请求共 86 次，均返回 200。请求和响应的 UTF-8 字节摘要逐条复核。 [首会话](environment.json) · [第四批会话](environment-batch04.json) · [核验结果](verification.json)

| 配置 | 核对结果 |
| --- | --- |
| 工作区与版本 | 分支 `codex/p2-gold-02-static-repair`，`bea6ca229129652f139e30c14a86dc6943f59261`。启动时仅存在原有 Batch02 审核 JSONL 的跟踪改动及未跟踪报告。 |
| Catalog 与 Rubric | Batch01 5 案、Batch02 25 案均与冻结原字节摘要、修订链、单案内容、Fixture、Rubric 匹配。生效快照 `66d8b71fa64be37d46767a2c34ee2debe93e6045e702b5a0edbb186a79933aef`。 |
| 模型 | `qwen3:4b-instruct-2507-q4_K_M`，库存摘要 `0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0`，两次读取 GGUF 原字节均为 `85e4a5b7b8ef0e48af0e8658f5aaab9c2324c76c1641493f4d1e25fce54b18b9`。 |
| 运行时 | Windows 11 26200 x64，Conda dev Python 3.13.15，SQLite 3.53.2，Ollama 0.40.13，CUDA RTX 2060 / driver 12.4。Python 依赖和实际隔离 Settings 逐项与 Pilot 相等，详情在两份环境 JSON 的 `pilot_parity`。 |
| 预算 | Ollama 上下文 8192，单并发。模型及 HTTP 上限 45 秒，实际 HTTP 超时按剩余 deadline 取较小值并逐次保存。Runtime 基础预算 60 秒，沿用各案 6 或 8 轮。 |
| 采样 | 请求 `temperature=0.0`、`seed=42`，带工具的请求均为 `parallel_tool_calls=false`。服务未回显实际 seed。服务日志记录 greedy、top_k=20、top_p=1、min_p=0、repeat_penalty=1 等生效采样配置。 |
| 预热 | 每个服务会话启动后一次 load-only，`done_reason=load`。逐案验证已驻留同一库存摘要与 8192 上下文。第四批为恢复未执行工作而另起会话并按相同策略预热。 |
| 隔离 | 每案独立内存 SQLite、拒绝操作的 Redis 替身、关闭沙箱写入/执行和远端业务配置。自然轨迹仅接冻结一次性 FixtureMCP。Python socket 限定专用回环端点，Ollama cloud 关闭。网关探针用拒绝执行的替身，四个探针均未触达该边界。 |
| 受控 Verifier | 真实 Runtime 的完成验证入口。观察集经真实网关与冻结 Fixture 回放取得。默认语义适配器的底层模型为空。016 补跑对照为无网络进程，设置与 Pilot 对照一致。 |

[前 15 案 Ollama 日志](ollama-server.txt) · [第四批 Ollama 日志](ollama-server-batch04.txt) · [016 对照环境](environment-controls-016.json) · [输入与版本清单](../p2-gold-06/version-manifest.json)

