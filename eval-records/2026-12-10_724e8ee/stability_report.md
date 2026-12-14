# CodeAgent 端到端评测稳定性报告（最终版 · 5 遍重复）

> 本报告为收官版本：原计划 10 遍重复，因百炼账户两次欠费拦截（见方法学注记），用户决定以已完成的 **5 遍有效运行**定稿，不再续跑。全部数字由 `analyze_stability_5run.py` 从 5 遍逐条记录（rows）独立重算，机器可读结果见 `stability_metrics_5run.json`；存储的 success 标记仅作交叉核对（差异 0 条），不作为统计来源。

## 实验设计

- **场景**：28 个自备场景（CORE 8 + EXTENDED 20，运行前冻结，`scenarios_extended.json` SHA-256 `5ef9196c…adf`）× **3 档工具调用预算**（tight 4 轮 / balanced 8 轮 / roomy 12 轮）= 每遍 84 次试验。
- **重复**：同一冻结配置完整重复 **5 遍**，共 **420 次试验**。
- **模型**：GLM-5.1，经阿里云百炼 DashScope 兼容模式调用；每条记录逐条校验模型 pin（420/420 均为 `glm-5.1`）。注：仓库默认主聊天模型为 qwen-plus，本实验的 GLM-5.1 口径与仓库默认口径分开标注，不混用。
- **成功判据**：运行以 `completed` 结束 **且** Verifier 接受。
- **可复现性边界**：运行时流式路径不发送 seed，live 试验天然有随机性——这正是做重复测量的原因；组件级测试为确定性套件，不在本报告范围（当前代码 83/83，见 `eval_rerun_report.md`）。

## 主结果

### 逐遍通过数

| 遍次 | CORE（/24） | EXTENDED（/60） | 合计（/84） | 合计通过率 | Token |
|---|---|---|---|---|---|
| Run 1 | 15 | 35 | 50 | 59.5% | 748,217 |
| Run 2 | 16 | 35 | 51 | 60.7% | 753,837 |
| Run 3 | 15 | 37 | 52 | 61.9% | 757,474 |
| Run 4 | 16 | 39 | 55 | 65.5% | 715,831 |
| Run 5 | 16 | 36 | 52 | 61.9% | 743,953 |
| **合计** | **78/120** | **182/300** | **260/420** | **61.9%** | **3,719,312** |

### 5 遍汇总（按集合）

| 集合 | pooled 通过 | 逐遍均值 ± 样本标准差 | 逐遍范围 |
|---|---|---|---|
| CORE | 78/120 = 65.0% | 65.0% ± 2.3% | 62.5%–66.7% |
| EXTENDED | 182/300 = 60.7% | 60.7% ± 2.8% | 58.3%–65.0% |
| **COMBINED** | **260/420 = 61.9%** | **61.9% ± 2.2%** | **59.5%–65.5%** |

### 5 遍汇总（按预算档）

| 档位 | pooled 通过 | 逐遍均值 ± 样本标准差 | 逐遍范围 |
|---|---|---|---|
| tight（4 轮） | 40/140 = 28.6% | 28.6% ± 2.5% | 25.0%–32.1% |
| balanced（8 轮） | 111/140 = 79.3% | 79.3% ± 3.9% | 75.0%–85.7% |
| roomy（12 轮） | 109/140 = 77.9% | 77.9% ± 3.0% | 75.0%–82.1% |

分集合×档位（pooled）：CORE tight 14/40（35.0%）、balanced 34/40（85.0%）、roomy 30/40（75.0%）；EXTENDED tight 26/100（26.0%）、balanced 77/100（77.0%）、roomy 79/100（79.0%）。

tight 档在两条线上都结构性偏低（CORE 35.0% / EXTENDED 26.0%）：4 轮预算本身就是这两套场景的设计区分点，不是运行波动。

## 场景×档位格子分类（84 格 × 5 遍）

- **恒过（5/5）：47 格**
- **恒挂（0/5）：28 格**
- **不稳定（1–4/5）：9 格**

波动只集中在 9/84 格（10.7%）；其余 75 格五遍结论完全一致——单遍结果（如 Run 1 的 50/84）对绝大多数格子是可复现的，重复测量主要修正的是这 9 格的归类。

### 恒挂格（28 格）

CORE：`code_pagination`（tight / balanced / roomy 全档）、`diagnose_quantity`/tight、`diagnose_timeout`（tight / roomy）、`recover_checkpoint`/tight、`recover_path`/tight。

EXTENDED：`x_denied_config`（全档）、`x_idem_webhook`（全档）、`x_recover_bad_regex`（全档）、`x_budget_deep`/tight、`x_checkpoint_sync`/tight、`x_code_cache_ttl`/tight、`x_code_chain3`/tight、`x_code_guard_order`/tight、`x_diag_payload`/tight、`x_diag_stock`/tight、`x_diag_token`/tight、`x_long_diag`/tight、`x_recover_renamed`/tight、`x_recover_unknown_code`/tight。

其中已定位原因的（详见 `eval_rerun_report.md`）：`x_long_diag` 为模型事实性错误（tight 恒挂，balanced/roomy 见下不稳定表）；`x_recover_bad_regex` 五遍中模型从未发出预设的非法正则，脚本化故障从未被触发；`x_idem_webhook` 从未调用 error_code_query。

### 不稳定格（9 格）

| 格子 | 通过遍数 |
|---|---|
| [extended] `x_diag_stock` / balanced | 1/5 |
| [extended] `x_dup_verify` / tight | 1/5 |
| [extended] `x_diag_stock` / roomy | 2/5 |
| [extended] `x_long_diag` / balanced | 2/5 |
| [extended] `x_long_diag` / roomy | 3/5 |
| [core] `code_cancel` / tight | 4/5 |
| [core] `diagnose_quantity` / balanced | 4/5 |
| [extended] `x_budget_deep` / roomy | 4/5 |
| [extended] `x_diag_payload` / balanced | 4/5 |

## 方法学注记（无效尝试，全部排除在统计外）

1. **PostgreSQL 中断（首轮启动时）**：Run 1 所用的本机 PG 实例已不存在，首批试验全部以 `harness_exception`（连接被拒）即时失败。已修复：启动 cluster 16/main 并按冻结契约重新置备，修复后每次运行前做 create/drop 预检。无效产物保留在 `results_run{2,3,4}_invalid_pgdown/`。
2. **百炼欠费拦截 #1**：Run 2 CORE 完成后，账户请求开始返回 HTTP 400 `Arrearage`（账户欠费）。污染了 Run 2 EXTENDED 首版与 Run 3 部分行，已隔离（`results_run2/extended_invalid_arrearage/`、`results_run3_invalid_arrearage/`），Run 2 EXTENDED 在账户恢复后全新重跑（35/60，即上表 Run 2 数据）。
3. **百炼欠费拦截 #2**：续跑至 Run 6 CORE 中途再次触发 `Arrearage`，序列立即停止、无重试；Run 6 半成品隔离于 `results_run6/core_invalid_resume/`，Run 7–10 未启动。用户随后决定以 5 遍定稿。
4. 有效 5 遍内：420 条记录 0 异常行、0 模型 pin 失败、存储标记与重算结果 0 差异；每遍使用独立的 per-trial 数据库（已 drop），逐条 rows 文件为持久记录。

## 简历可用摘要（resume-ready summary）

> CodeAgent 端到端评测在冻结配置下完整重复 5 遍（28 个自备场景 × 3 档调用预算 × 5 = 420 次试验，GLM-5.1（百炼）实测，逐条记录可复算）：合计通过率 **61.9%（260/420）**，逐遍均值 **61.9% ± 2.2%**（范围 59.5%–65.5%）；核心集 65.0% ± 2.3%，扩展集 60.7% ± 2.8%。按预算档：tight（4 轮）28.6%、balanced（8 轮）79.3%、roomy（12 轮）77.9%——tight 档低通过率是 4 轮预算的结构性限制。84 个场景×档位格子中 47 格五遍恒过、28 格恒挂、仅 9 格不稳定，单遍结论对 89% 的格子可复现。5 遍共消耗 3,719,312 token。

---

*数据来源：`results/`、`results_run2/`、`results_run3/`、`results_run4/`、`results_run5/` 下 core/ 与 extended/ 的 rows_*.jsonl；重算脚本 `analyze_stability_5run.py`，结果 `stability_metrics_5run.json`。*
