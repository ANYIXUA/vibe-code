# CodeAgent 测评记录

两批测评的原始记录（报告、冻结配置、harness、逐条 trial 记录、组件测试日志），
保留原样以便复算。失败与作废批次（目录名带 `invalid`）一并保留并已标注，
不计入统计。

## 2026-12-10_724e8ee/

- 被测代码：`724e8ee`（2026-12-07）
- 组件测试：五套 83/83（网关 21、Schema 12、权限 17、预算 8、幂等 25）
- 端到端：28 场景 × 3 档预算 × 5 遍 = 420 次，glm-5.1（百炼），
  通过率 260/420 = 61.9% ± 2.2%（tight 28.6% / balanced 79.3% / roomy 77.9%）
- 报告：`eval_rerun_report.md`、`stability_report.md`，冻结配置：`config_frozen.json`

## 2026-12-14_a7ef8d9/

- 被测代码：`a7ef8d9`（含约束保留 + 工作区工具去重、MAE 两个 Skill）
- 组件测试：旧五套 83/83；新增/改动 8 文件 271/272（唯一失败为 PATH 环境问题，
  补 venv bin 后单测通过）
- 端到端：同冻结口径先跑 1 遍，50/84 = 59.5%。1 遍为冒烟/回归检查，
  不能替代上一批 5 遍的 61.9% ± 2.2%
- 限定：约束保留开关 `codeagent_user_constraints_enabled` 在本次端到端中未开启，
  该功能仅有组件测试覆盖
- 报告：`report.md`

## 口径说明

- 成功定义：run 以 `completed` 结束且 harness `TaskVerifier` 接受。
- glm-5.1 仅为端到端测评驱动模型；仓库主配置模型为 qwen-plus。
- 记录中的绝对路径为测评机器上的原始路径，未做改写。

## 2026-12-14_longtask-soak_a7ef8d9/

- 被测代码：`a7ef8d9`；假模型 + 慢工具、真链路、真墙钟，零模型 API 费用
- 单任务连续执行上限实测 1 小时硬顶（elapsed 3600.02 秒 deadline_exceeded）；
  30 分钟浸泡中 kill -9 Worker 后 314 秒恢复续跑，取消 10.1 秒生效，
  等待确认 609 秒不占 deadline
- T3 并发补跑（2026-12-15）：1 长 + 20 短同队列、2 Worker，21/21 completed、
  零重复；短任务等待 max 585.0 秒（正常排队、无饿死），长任务未被拖慢
- 已知边界：无 side-effect adapter 的工具在恢复窗口为 at-least-once（step 19 重复一次）；
  T3 为单机 2 Worker + fakeredis，不外推生产并发规模；默认 deadline 60 秒，1 小时需显式配置
- 报告：`REPORT.md`，方案：`PLAN.md`
