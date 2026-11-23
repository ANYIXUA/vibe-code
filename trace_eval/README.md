# CodeAgent 任务轨迹评测

在项目根目录运行，要求 Python 3.10 或更新版本。采集和评测只使用 Python 标准库。规格、实现方案与验收记录位于 [任务轨迹评测规格](../specs/001-task-trace-evaluation/spec.md)。

## 运行内置样例

```powershell
python -m trace_eval report trace_eval/examples/traces.jsonl --cases trace_eval/examples/cases.jsonl --reviews trace_eval/examples/reviews.jsonl --compare baseline candidate --out-dir reports/task-trace-eval-demo
```

打开输出目录的 `report.md` 查看单次诊断、失败分布和配对结果。`report.json` 包含完整的脱敏事件索引、参考根因与预测根因的对照表、未配对的任务。样例里特意保留了一个人工参考判为答非所问、轨迹里却缺少对应证据的案例，可观察评测器如何报告未知。全部 12 条样例与参考标注均为合成数据。

## 评测一个真实任务

1. 记录已运行任务的 ID，并通过环境变量 `CODEAGENT_EVAL_TOKEN` 提供能够查看该任务的账号令牌。
2. 采集器向 `--api-base` 指定的 API 根地址发出 GET 请求，分页读取任务事件。服务端执行原有身份与租户校验。远程地址使用 HTTPS，开发机器可使用回环 HTTP。
3. 用相同的案例标识标注同一个业务问题。重复实验时递增 `--repeat`。Prompt、工具、编排和模型的标签由实验执行者按实际配置填写。

```powershell
python -m trace_eval collect TASK_ID --api-base http://127.0.0.1:8000/api/v1 --case-id explain-monitor --variant baseline --repeat 1 --prompt p1 --tools t1 --orchestration o1 --model MODEL_ID --out reports/my-eval/before.jsonl
python -m trace_eval report reports/my-eval/before.jsonl --out-dir reports/my-eval/result
```

采集时保留事件序号、阶段、时间戳、可用的轮次、调用标识和结构化错误。用户提问、答复正文、工具参数与结果正文不写入导出文件。运行中的任务可获取当时的快照，状态在分页期间变化时需重新采集。页大小默认 50，单次事件数上限默认 10000，可通过 `--page-size` 和 `--max-events` 调整。

## 给任务添加业务验收

每个输入文件均为 UTF-8 JSONL，每行一个 JSON 对象。手工导入时按照原有任务详情的 `task` 对象以及事件接口的 `events` 数组组装一行，可参考 [轨迹样例](examples/traces.jsonl)。原始的自由文本字段会在读取时被丢弃。

- **案例约束**按 `case_id` 关联。在看结果前写下任务指令和允许请求的工具。省略 `allowed_tools` 代表没有这项断言，空数组代表这次只需要回答。系统只将明确的范围违例自动计入，工具是否实际执行可以回查后续事件。[案例格式](examples/cases.jsonl)
- **独立复核**按 `task_id` 关联。评审者通过有权查看的原任务核对交付物，填写布尔值 `goal_met` 和可选的 `expected_cause`。未核查的字段省略。参考根因只参与评分，不能为具体归因提供证据。[复核格式](examples/reviews.jsonl)
- **根因口径**包括 `tool_misuse`、`context_overflow`、`api_timeout`、`permission_denied`、`goal_mismatch`、`budget_limit`、`verification_failure`、`model_protocol`。缺少充分线索用 `unknown`，没有当前失败用 `none`。一次任务可含多个中间信号，主因只对应本次结局。

## 验证一次改进

从报告中选一个失败案例，记录其任务号、事件序号和证据字段。在新配置上执行同一业务任务，保留原有案例约束，再采集新的任务 ID 和独立标注。例如只改 Prompt，应固定工具、编排和模型标签。

```powershell
python -m trace_eval report reports/my-eval/before.jsonl reports/my-eval/after.jsonl --cases reports/my-eval/cases.jsonl --reviews reports/my-eval/reviews.jsonl --compare baseline candidate --out-dir reports/my-eval/comparison
```

报告按案例和重复编号匹配，显示每个匹配任务的前后诊断。构造的合成轨迹只与合成轨迹配对。业务改善和退化只统计双方都有明确业务标注的配对。不同工作负载、多个配置同时更改或很少的样本，适合定位下一轮实验。任务 API 暂未提供具体模型或 Prompt 版本时，报告显示未标注。

## 指标分母

| 指标 | 分子 | 分母 |
| --- | --- | --- |
| 业务达成 | 标注为已满足交付要求 | 有业务复核的任务 |
| 归因与参考相符 | 预测根因与独立参考一致 | 有参考根因的任务 |
| 失败原因可定位 | 能指出具体原因 | 技术失败、业务未达标和部分交付任务 |
| 配对业务改善 / 退化 | 同一案例从未达标到达标 / 从达标到未达标 | 两边均通过独立复核的配对数 |

分母为零时显示无可计分样本。按数据来源、配置版本分别统计的结果位于 JSON 报告。需要测量线上业务达成时，使用有代表性的真实任务样本，并请评审者在看到自动归因前独立标注。
