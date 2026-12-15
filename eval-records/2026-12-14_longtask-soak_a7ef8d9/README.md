# 长任务浸泡压测记录（2026-12-14，被测代码 a7ef8d9）

假模型 + 慢工具、真 Worker/PostgreSQL/租约/checkpoint、真墙钟的长任务压测。
方案见 `PLAN.md`，完整结论与限定见 `REPORT.md`，原始采样在 `results/<档位>/`。

- T0 冒烟：15 步 × 20 秒，332 秒 completed，零重复
- T1a 杀 Worker：第 10 分钟 kill -9，314 秒恢复续跑完成；step 19 重复执行一次
  （无 side-effect adapter 的工具在「工具完成、checkpoint 未落盘」窗口为 at-least-once）
- T1b 取消：取消请求到终态 10.1 秒
- T1c 等待确认：等待 609 秒，租约释放、elapsed 冻结，确认后正常续跑
- T2 上限档：deadline 3600 秒硬顶，elapsed 停在 3600.02 秒以 deadline_exceeded 收尾
- T3 并发档（2026-12-15 补跑）：1 长（30 步×30 秒）+ 20 短（2 步×12 秒）
  同队列、2 Worker，21/21 completed、零重复；短任务等待 min/中位/max
  0.1/295.1/585.0 秒（单空闲 Worker 串行排队，无饿死），执行中位 30.5 秒；
  长任务 973 秒完成、租约剩余最小 274 秒，未被短任务拖慢

限定：T0/T1a/T1b 为真实 Redis + PostgreSQL；T1c/T2/T3 因环境重启改用
fakeredis + 内嵌 PostgreSQL 重跑（第一次 T1c 作废记录保留在
`results/T1c-interrupted-vm-restart/`）。默认 deadline 仍为 60 秒，
1 小时需显式配置。确认 TTL 本次由默认 300 秒调至 3600 秒。

发布脱敏说明：`run_tier.py`/`infra_daemon.py` 中本地测试用的密钥字面量已替换为
`<local-test-value-redacted>`，数据库连接串文件 `soak_dsn.txt` 与进程 pid 文件未纳入；
复跑时填入本地测试值即可。日志中的绝对路径为压测机器原始路径，未改写。
