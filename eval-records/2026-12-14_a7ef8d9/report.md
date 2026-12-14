# CodeAgent 新代码测评重跑报告（组件全量 + 端到端 1 遍）

日期：2026-12-14 · 被测代码：`~/workspace/vibe-code-a7ef8d9`（独立 worktree，detached HEAD
`a7ef8d9c45bcca39a40b024adbab483ee55bedc0`，含 `479c389` 约束保留+工作区去重、
`a7ef8d9` MAE 两个 Skill）· 对照基线：旧测评冻结于 `724e8ee`（2026-12-10），
材料在 `~/workspace/codeagent-eval-rerun/`，未覆盖、未改动。
旧仓库 `~/workspace/vibe-code` 的未提交改动与 `.venv-eval/` 未触碰（跑完复核状态一致）。

> **定位声明：端到端只跑了 1 遍（84 次 trial），这是冒烟/回归检查，
> 不能替代旧的 61.9% ± 2.2%（5 遍 420 次），本报告不把 1 遍数字表述为新版通过率结论。**

## 结论速览

- **组件测试：旧五套 83/83 全过**（与旧版逐项一致）；新增/改动 8 个文件 271/272，
  唯一失败是环境问题（见下），补上 PATH 后单测通过。合计 354/355（按原样跑法计）。
- **端到端 1 遍：50/84 = 59.5%**（core 16/24 = 66.7%，extended 34/60 = 56.7%），
  落在旧代码 5 遍逐遍区间（59.5%–65.5%）的下沿，与旧第 1 遍数字相同。
  1 遍的波动量级（旧 5 遍样本标准差 2.2 个百分点）下，**看不出新代码带来可分辨的升降**。
- **逐格对比无回归信号**：旧恒过 47 格新跑过 46 格（1 格因模型发非法参数挂掉，
  见下）；旧恒挂 28 格新跑过 0 格——去重/约束改动没有救回任何恒挂格
  （且约束功能在本次冻结条件下根本没开启，见「重要限定」）。
- 两个新现象值得后续留意：`invalid_arguments` 出现 2 次（旧 420 次中 0 次）、
  `model_response_too_large` 出现 2 次；从 diff 看两者都不是新提交引入的校验变化，
  更像模型输出方差，但 1 遍样本无法定性。

## 重要限定：约束保留在端到端里没有开启

`479c389` 新增开关 `codeagent_user_constraints_enabled`，**默认 False**；
旧 harness 的冻结 settings 没有设置它，本次为保持与旧测评条件一致也没有打开。
因此本次端到端实际测到的是：工作区去重、ContextBuilder/Verifier/网关约束层的
代码路径（约束层在无约束时不拦截）、MAE Skill 注册（不在场景工具集内）。
**约束保留功能本身只被组件测试覆盖（75 个用例全过，其中 runtime 测试显式开开关），
端到端效果未测。** 若要测它，需要单独一档「开开关」的跑法，且那将与旧 61.9%
不是同一条件，不能直接对比。

## 跑法与冻结条件

- 组件测试：在新 worktree 内用旧仓库 `.venv-eval` 的 python 逐文件跑 pytest
  （`component/run_component.sh`，JUnit XML + 日志在 `component/`）。
  import 指向新代码的验证：cwd 为新 worktree，且预先打印
  `app.services.codeagent_agent_runtime.__file__` 与
  `app.services.codeagent_tool_gateway.__file__`，均位于
  `/home/hatch/workspace/vibe-code-a7ef8d9/app/services/` 下。
  存储型测试用 `VIBE_TEST_POSTGRES_URL` 指向本地 `codeagent_test` 库。
  环境插曲：本地 PostgreSQL 集群处于重置状态（未运行、密码不符、`codeagent_test`
  库不存在），按旧冻结的 admin URL 恢复了 postgres 密码并建库后才开跑；
  这只影响本地测试库，不影响被测代码与场景语义。
- 端到端：复用旧 harness（A1/A2 适配原样，文件与旧版逐字相同，SHA-256
  `c807dc8b…` 与冻结记录一致）；core 套件 `agent_loop_eval_core_glm.json`
  （`d5360ada…`）、extended 套件 `scenarios_extended.json`（`5ef9196c…`）
  哈希均与 `config_frozen.json` 一致。runner 复制到本目录后只改了路径
  （REPO→新 worktree、BASE/HARNESS→本目录、python→旧 `.venv-eval`、
  trial 库名前缀 `evalrerun_`→`eval1214_`），无其他改动，diff 已核对。
- 冻结条件与旧测评一致：glm-5.1 经百炼 DashScope、temperature 0、
  28 场景 × 3 档（tight 4 / balanced 8 / roomy 12 轮）、每 trial 独立
  PostgreSQL 库（跑后删除）、成功 = `stop_reason=completed` 且 harness
  TaskVerifier 接受、3 分片并行、网络失败最多重试 1 次（本次 0 次触发）。
  凭据只经 dynamic credential surrogate 以 `QWEN_API_KEY` 环境变量传给子进程。
- 开跑前百炼可用性检查：`chat.py --model glm-5.1` 最小请求正常返回
  （model=glm-5.1），无 Arrearage/限流/401。
- 漂移检查：`AgentRunRequest`/`AgentRuntime` 构造签名、流式
  `stream_chat_with_tools`、4 个 fixture 工具在注册表中均与 harness 假设一致；
  Verifier 新增的约束校验在无约束时不改变判定。**未做任何 harness 语义适配。**

## 组件测试逐项

旧五套（与旧报告 WS1 同清单）：

| 套件 | 文件 | 结果 | 旧版 |
|---|---|---|---|
| 网关主链 | test_codeagent_tool_gateway.py | 21/21 | 21/21 |
| Schema 校验 | test_codeagent_tool_gateway_invalid_inputs.py + test_codeagent_argument_contract.py | 8/8 + 4/4 = 12/12 | 12/12 |
| 权限 | test_codeagent_rbac.py + test_codeagent_api_rbac.py | 14/14 + 3/3 = 17/17 | 17/17 |
| 预算账本 | test_codeagent_budget_ledger.py | 8/8 | 8/8 |
| 幂等账本 | test_codeagent_tool_call_store.py + test_codeagent_retry_replay.py | 17/17 + 8/8 = 25/25 | 25/25 |
| **合计** | | **83/83** | 83/83 |

新增/改动文件：

| 文件 | 结果 |
|---|---|
| test_codeagent_constraints.py | 38/38 |
| test_codeagent_constraint_runtime.py | 20/20 |
| test_codeagent_constraint_enforcement.py | 17/17 |
| test_codeagent_workspace_dedup.py | 33/33 |
| test_mae_skills.py | 53/53 |
| test_codeagent_context_builder.py | 29/29 |
| test_codeagent_dynamic_loop.py | 48/48 |
| test_codeagent_sandbox_paths.py | 33/34（1 失败，见下） |
| **合计** | **271/272** |

唯一失败：`test_workspace_snapshot_execution_cannot_observe_nested_secrets`，
报错 `FileNotFoundError: 'python'`——测试用裸 `python` 起子进程，而本次跑法
PATH 里只有 `python3`（venv 未激活）。把 `.venv-eval/bin` 加入 PATH 后该单测
通过。判定为**环境问题而非新代码回归**；但也说明该测试对运行环境有隐含假设，
在干净环境（无 `python` 别名）下会假失败，值得在测试里改用 `sys.executable`。
未修改任何 CodeAgent 源码。

## 端到端 1 遍结果

完整性：84/84 trial 有记录，84 次 attempt，0 harness 异常、0 网络失败、0 重试；
模型 pin 核验 84/84（每行 response model 均为 glm-5.1）。
Token：81/84 行用量已知，合计 675,286，平均 8,337/trial（已知行），平均 4.25 轮；
3 行用量未知（2 行 `model_response_too_large` + 1 行成功但 usage 缺失）。

| 线 | 总计 | tight | balanced | roomy |
|---|---|---|---|---|
| core（8×3） | 16/24 = 66.7% | 3/8 = 37.5% | 7/8 = 87.5% | 6/8 = 75.0% |
| extended（20×3） | 34/60 = 56.7% | 5/20 = 25.0% | 14/20 = 70.0% | 15/20 = 75.0% |
| **合计（28×3）** | **50/84 = 59.5%** | 8/28 = 28.6% | 21/28 = 75.0% | 21/28 = 75.0% |

对照旧代码：5 遍逐遍合计 59.5% / 60.7% / 61.9% / 65.5% / 61.9%
（合并 260/420 = 61.9% ± 2.2%）；分档合并 tight 28.6% / balanced 79.3% /
roomy 77.9%。本次 tight 与旧合并值相同，balanced/roomy 各低约 3–4 个百分点，
都在单遍波动范围内。

按类别：simple_qa 15/15 = 100% · code_analysis 11/21 = 52.4% ·
multi_tool_diagnosis 14/27 = 51.9% · failure_recovery 10/21 = 47.6%
（旧第 1 遍：100% / 57.1% / 48.1% / 47.6%）。

stop_reason 分布：`completed` 50 · `verifier_correction_exhausted` 28 ·
`verification_failed` 2 · `invalid_arguments` 2 · `model_response_too_large` 2。
无 `duplicate_tool_call` 停止（去重相关场景 x_dup_verify balanced/roomy 通过、
tight 失败原因与旧版相同：事实错 + 缺 view_source_code 证据）。

### 两个新现象

- **`invalid_arguments` ×2**（x_code_chain3/balanced、x_budget_deep/roomy）：
  模型发出 Schema 非法的工具参数，网关按设计直接终止该 run。旧 5 遍 420 次
  从未出现（旧报告明确记录）。查 diff：`479c389` 对网关的改动是约束层，
  Schema 校验本身未变，且约束未开启时不拦截——没有证据表明是新代码变严；
  但 0/420 → 2/84 的出现率变化在 1 遍内无法排除模型侧分布漂移，后续若补跑
  应重点看这一项。它直接吃掉了 1 个旧恒过格（x_code_chain3/balanced）。
- **`model_response_too_large` ×2**（code_pagination balanced/roomy）：
  模型单次响应超过接收上限，该代码路径在旧版已存在、非新提交引入；
  code_pagination 本就是旧恒挂格（balanced/roomy 旧版死于单个事实字段），
  这次换了死法，结果不变。另有 1 行成功 trial 的 token 用量未知
  （x_diag_payload/roomy），同属流式用量记录缺口。

## 与旧 5 遍逐格对比

旧格子分类来自 `stability_metrics_5run.json`（47 恒过 / 28 恒挂 / 9 不稳定）：

- **旧恒过 47 格 → 新跑过 46 格**。唯一挂掉：extended `x_code_chain3/balanced`
  （`invalid_arguments`，见上）。无其他回归嫌疑格。
- **旧恒挂 28 格 → 新跑过 0 格**。去重改动没有救回任何恒挂格；
  约束功能未开启（见限定），MAE Skill 不在场景内，所以本就没有针对恒挂格
  的修复机制被测到——这与改动内容相符，不构成负面证据，但也**不能宣称
  新改动提升了端到端通过率**。
- **旧不稳定 9 格 → 新跑过 4 格**：过的是 code_cancel/tight（旧 4/5）、
  diagnose_quantity/balanced（4/5）、x_diag_payload/balanced（4/5）、
  x_diag_stock/roomy（2/5）；挂的是 x_budget_deep/roomy（4/5，
  `invalid_arguments`）、x_diag_stock/balanced（1/5）、x_dup_verify/tight（1/5）、
  x_long_diag/balanced（2/5）、x_long_diag/roomy（3/5）。表现与各自旧通过率相符。

## 失败清单（34 个）

逐条（set / case / 档 / stop_reason / verifier 原因）见 `metrics.json` 的
`failures`；原始 per-item 记录在 `results/{core,extended}/rows_*.jsonl`
（含全部工具调用与最终答案），attempt 记录在同目录 `attempts_*.jsonl`，
worker 日志在同目录 `worker_shard*.log`。失败构成与旧版同型：
28/34 死于 verifier 纠正耗尽，原因仍以事实错（WRONG_FACT）、
证据/来源缺失（MISSING_TOOL / ANSWER_SOURCES_NOT_OBSERVED_OR_MISSING）为主；
x_idem_webhook 三档仍因模型不调用 error_code_query 而挂，
x_recover_bad_regex 三档仍因模型不犯那个错而 FAILURE_RECOVERY_NOT_EXERCISED，
与旧报告的场景级发现一致。

## 产出文件

- `report.md`（本文件）
- `metrics.json`：全部汇总数字、逐格对比、失败清单（由 `analyze.py` 从 rows 复算）
- `component/`：16 个文件的 pytest 日志 + JUnit XML + `run_component.sh`
- `results/{core,extended}/`：rows / attempts / worker 日志；`results/*_parent.log`
- `runner/`、`harness/`、`scenarios_extended.json`：本次实际使用的副本（路径已改）
- 被测代码 worktree：`~/workspace/vibe-code-a7ef8d9` @ `a7ef8d9c`

## 后续建议（不在本次授权内，未执行）

1. 若要给新版代码一个可引用的通过率，需在同一冻结条件下补跑至 5 遍；
   本次 1 遍只能说「无明显回归」。
2. 约束保留要端到端验证，需单开一档 `codeagent_user_constraints_enabled=True`
   的跑法，并设计带用户约束的场景——现有 28 场景测不到它。
3. `invalid_arguments` 出现率值得在补跑时盯住；若持续出现，再查模型侧
   参数生成与网关 Schema 的对齐。
4. sandbox_paths 测试改用 `sys.executable` 消除 PATH 隐含假设（改源码需另行授权）。
