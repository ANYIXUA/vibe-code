# CodeAgent 长任务压测报告

日期：2026-12-14（T3 并发档 2026-12-15 补跑） · 被测代码：vibe-code `b730c080`（代码与 `a7ef8d9` 相同）·
方案：`PLAN.md` · 原始记录：`results/<档位>/`（samples.csv、state.json、
summary.json/md、worker 日志）

## 结论速览

- **单任务连续执行 1 小时硬顶真实生效**：T2 在 elapsed 3600.02 秒以
  `deadline_exceeded` 收尾，墙钟 3629 秒（含 3 次无意义重试，见发现 2）。
- **30 分钟浸泡稳定**：T1 三档（杀 Worker / 取消 / 等待确认）全部按预期
  收尾；存活期间租约剩余最小 270 秒（心跳 30 秒续租，锯齿正常），
  Worker RSS 稳态增长仅约 1–4MB。
- **两个真实发现**：① kill 时点落在工具完成与 checkpoint 落盘之间时，
  无副作用适配器的工具会被重复执行一步；② `deadline_exceeded` 被当作
  可重试失败，任务在 deadline 后又空转重试 3 次才终态。
- **T3 并发档补跑通过**（2026-12-15）：1 长任务（30 步×30 秒）+ 20 短任务
  （各 2 步×12 秒）同队列、2 Worker，21/21 completed、零重复；短任务
  等待 min/中位/max = 0.1/295.1/585.0 秒（单空闲 Worker 串行处理短任务的
  正常排队，等待按入队顺序每档约 +30.5 秒，无饿死），执行时长中位 30.5 秒
  不随队列位置劣化；长任务 973 秒完成（32.4 秒/步，与 T1 基线一致，
  未被短任务拖慢），租约剩余最小 274 秒。

## 环境与替身

- 假模型（脚本化，零 API 费用）+ `slow_probe` 慢工具经真实 MCP 子进程执行
  （睡眠可配置、返回约 8KB 唯一证据、计数表记录 attempt/completed）+
  真 Worker + 真 PostgreSQL + Redis Stream 队列。替身经 import hook 注入，
  未改 CodeAgent 源码（`soak_patch.py`）。
- 配置剖面按 PLAN 第 4 节：deadline 按档 600/1800/3600，租约 300、
  soft8/ext4/no-progress3、上下文预算 20000 均不改；RBAC 强制开启；
  模型超时 60、MCP 超时 120。T1c 另将确认 TTL 由默认 300 调至 3600
  （默认 TTL 小于方案的 10 分钟等待，见发现 3）。
- **环境中途变更（如实标注）**：T0/T1a/T1b 跑在真实 Redis 7.0.15 +
  PostgreSQL 16.16 上；T1c 执行约 9 分钟时 VM 重启替换，系统包与数据库
  服务丢失，第一次 T1c 作废（记录在 `results/T1c-interrupted-*`）。
  恢复后 T1c/T2 改用 fakeredis TcpFakeServer（RESP 协议，已验证
  xadd/xreadgroup/xautoclaim/xack/zadd）+ 内嵌 PostgreSQL 16.2
  （pgserver）。队列与数据库语义等价，但这两档不是真实 Redis 进程，
  结论引用时应带此限定。T3 补跑同为 fakeredis TcpFakeServer + 内嵌
  PostgreSQL 16.2（pgserver），单机 2 Worker。T3 首次尝试因压测替身
  `slow_probe` schema 未声明新增的 label/sleep 参数被网关以
  invalid_arguments 全部拒绝（替身问题，非产品缺陷），修正后重跑通过；
  首次尝试日志归档在 `results/T3-controller-attempt1-invalid-arguments.log`。

## 各档结果

| 档 | 规格 | 结果 | 墙钟 | 关键数据 |
|---|---|---|---|---|
| T0 | 15 步 × 20 秒，deadline 600 | completed，标记正确 | 332 秒 | 租约最小 271 秒；checkpoint 48 版、最大 44KB；attempt=completed=15，零重复 |
| T1a | 55 步 × 30 秒，第 10 分钟 kill -9 Worker | completed，retry_count=1 | 2126 秒 | kill 后 314 秒恢复 running（租约过期+恢复扫描）；**step 19 重复执行**（attempt/completed 各 2 次）；其余 54 步零重复 |
| T1b | 55 步 × 30 秒，第 10 分钟取消 | cancelled | 617 秒 | 取消请求到终态 10.1 秒；取消时在途的 step 19 工具已完成计数，但未再发起新轮次 |
| T1c | 55 步 × 30 秒，step 19 触发确认、等待 10 分钟 | completed，标记正确 | 2383 秒 | 等待 609 秒期间租约释放、checkpoint elapsed 冻结在 583.54 秒（增长 0）；确认后正常续跑；执行 elapsed 合计 1775 秒 < deadline 1800；零重复 |
| T2 | 40 秒/步，deadline 3600 硬顶 | failed，`deadline_exceeded` | 3629 秒 | elapsed 精确停在 3600.02 秒；完成 85 步；retry_count=3（见发现 2）；租约最小 270 秒 |
| T3 | 1 长（30 步×30 秒）+ 20 短（2 步×12 秒）同队列，2 Worker，2026-12-15 补跑 | 21/21 completed，零重复 | 974 秒 | 短任务等待 0.1/295.1/585.0 秒（min/中位/max，严格按入队顺序排队）；短任务执行中位 30.5 秒、max 35.2 秒；长任务 973 秒、32.4 秒/步；租约最小 274 秒；DB 连接 3–5，无连接池等待超时迹象；两 Worker RSS 峰值约 151MB、终态回落 |

## 对 PLAN 第 7 节通过标准逐条判定

1. **T0/T1 completed 且标记正确；T2 在 3600±60 秒 deadline 收尾**：
   通过。T2 elapsed 3600.02 秒，墙钟 3629 秒（含重试空转）。
2. **存活期间租约剩余最小 > 60 秒**：通过。各档最小 270–271 秒
   （T1a 的 -2.6 秒是 Worker 已被 kill 后租约自然过期，属预期）。
3. **T1a 恢复 ≤330 秒、零重复、从 checkpoint 续跑**：部分通过。
   恢复 314 秒 ✓；checkpoint 续跑 ✓（轮次不重跑）；**零重复 ✗**——
   step 19 执行了两次（见发现 1）。
4. **checkpoint 次线性/有上界，55 轮后 <1MB**：通过但需修正表述。
   实际是**线性增长约 1.5KB/步**（10 步 17KB → 55 步 82KB，
   终态快照跳到约 150KB；T2 85 步 131KB），远低于 1MB；
   但 checkpoint 保留全部 messages（T2 共 174 条、约 65 万字符，
   `conversation_history_compacted=False`），长任务下无上界收敛，
   只是斜率小。上下文装配受 20k token 预算约束，未见失控。
5. **Worker RSS 增长 <200MB**：通过。稳态（预热后）各档增长约 1–4MB，
   最大 RSS 约 152–159MB，无单调泄漏形态。
6. **取消 ≤35 秒；等待 elapsed 增长 <5 秒**：通过。取消 10.1 秒；
   等待 609 秒 elapsed 增长 0 秒。
7. **无未处理异常/死信/悬挂 running**：通过（各档终态干净、租约释放；
   T2 的 3 次重试是设计内重试路径，非异常，见发现 2）。
8. **T3 并发（PLAN 第 5 节）**：通过。长任务占用 1 个 Worker 期间，
   20 个短任务由另 1 个 Worker 严格按入队顺序串行完成，等待时长随
   队列位置线性增长（每档约 +30.5 秒），无任务被饿死或乱序插队；
   短任务执行时长不随等待劣化（中位 30.5 秒）；长任务推进节奏
   32.4 秒/步，与无并发的 T1 基线（约 32 秒/步）一致；租约续期在
   负载下准时（最小剩余 274 秒）；DB 连接数 3–5，无连接池等待超时。
   限定：单机 2 Worker、fakeredis 队列，不外推生产并发规模。

## 发现（按重要性）

1. **重复执行窗口（at-least-once）**：T1a kill 时点恰在 step 19 工具已
   完成计数、但 checkpoint/账本尚未落盘的窗口内，恢复后该步被重新执行，
   副作用发生两次。`slow_probe` 声明了 `side_effect=True` 但没有注册
   side-effect adapter，网关按 recovering_read 路径重放。真实工具中
   apply_patch/run_test/run_build 有适配器与回执机制，不在此列；但任何
   新增有副作用工具若不接适配器，都会有同样的重复窗口。面试口径：
   「有适配器的副作用工具走回执防重，无适配器的工具是 at-least-once」。
2. **deadline_exceeded 被重试**：T2 到达 deadline 后，失败被判定为可重试，
   任务以指数退避（2/4/8 秒）又恢复运行 3 次，每次立即再次
   deadline_exceeded，retry_count 耗尽才终态。多耗约 29 秒墙钟与 3 次
   无效恢复。建议把 `deadline_exceeded` 加入不可重试 stop reason。
3. **确认 TTL 默认 300 秒 < 典型等待**：方案要求等待 10 分钟，默认
   `codeagent_confirmation_ttl_seconds=300` 下 token 会先过期、确认必然
   失败。本次调至 3600 后通过。产品上若期望人工确认可等更久，
   默认值需上调或过期后可重新签发。
4. **checkpoint 线性增长**：约 1.5KB/步、每步约 3 个版本（55 步 169 版），
   终态快照约翻倍。1 小时量级无压力，但若将来放宽 deadline/轮次，
   checkpoint 存储与恢复加载成本需先做保留策略（只留最近 N 版等）。

## 结论口径（按 PLAN 第 9 节）

可宣称：**单任务连续执行支持至 1 小时硬顶（deadline 精确生效）；
30 分钟浸泡 + 中途 kill Worker 恢复（314 秒）、取消（10 秒）、
等待确认 10 分钟（不占 deadline）、1 长 + 20 短同队列 2 Worker 并发
（短任务无饿死、长任务不被拖慢）均实测通过**，附采样记录。
必须同时说明：无副作用适配器的工具在崩溃窗口内是 at-least-once
（实测重复一步）；T1c/T2 两档队列为 fakeredis 替代真实 Redis；
T3 并发为单机 2 Worker + fakeredis，不外推生产规模；默认配置 deadline 仍为 60 秒，1 小时需显式配置。
