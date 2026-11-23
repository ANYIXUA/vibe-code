# 实现与验收记录

| 任务 | 对应规格 | 验收入口 | 状态 |
| --- | --- | --- | --- |
| 接通鉴权、分页和轨迹最小化导出 | FR-01 | [分页采集](../../tests/test_task_trace_eval.py#L156)、[HTTP 鉴权和重定向](../../tests/test_task_trace_eval.py#L270)、[项目路由与 PostgreSQL](../../tests/test_task_trace_eval.py#L322)、[检索隔离](../../tests/test_task_trace_eval.py#L49) | 已通过 |
| 实现四类失败及未知原因的事件级归因 | FR-02 | [错误字段定位](../../tests/test_task_trace_eval.py#L58)、[底层错误优先级](../../tests/test_task_trace_eval.py#L183)、[模型网关字段](../../tests/test_task_trace_eval.py#L237)、[原生调用编号](../../tests/test_task_trace_eval.py#L258) | 已通过 |
| 覆盖重试、暂停、取消、部分交付和坏轨迹 | FR-03 | [重试与暂停](../../tests/test_task_trace_eval.py#L87)、[序号缺口与冲突](../../tests/test_task_trace_eval.py#L130)、[同次执行中的过期异常](../../tests/test_task_trace_eval.py#L147) | 已通过 |
| 加入案例约束与独立人工复核 | FR-04 | [技术完成但业务失败、参考根因隔离与指标分母](../../tests/test_task_trace_eval.py#L107) | 已通过 |
| 生成可回查的报告及四类改进实验 | FR-05 | [合成来源披露](../../tests/test_task_trace_eval.py#L213)、[Windows 中文命令输出](../../tests/test_task_trace_eval.py#L41)、[样例运行命令](../../trace_eval/README.md) | 已通过 |
| 实现同案例配对比较 | FR-06 | [配置变化](../../tests/test_task_trace_eval.py#L198)、[改善与退化、缺失复核](../../tests/test_task_trace_eval.py#L220)、[合成与实际来源](../../tests/test_task_trace_eval.py#L251) | 已通过 |

## 验收结果

2026-11-19 在 Windows 和临时 PostgreSQL 16 上运行，17 项专项验收通过。HTTP 协议测试检查 Bearer 认证、拒绝重定向和分页，路由集成测试通过现有 FastAPI 路由读取 PostgreSQL 中的任务事件。采集所得的调用编号可以直接对应原任务记录。

后端全套 1655 项按互不重叠的测试文件分为四组，1651 项通过，4 项跳过。跳过项涉及 Docker 沙箱、Windows 符号链接权限和 POSIX 所有权。已有的 3 项工作区目录链接测试通过，并产生 Windows 子进程输出解码警告。

内置的 12 条合成轨迹中，有 10 条提供参考根因，9 条自动归因与参考一致。出现失败、业务未达标或部分交付的 8 条中，6 条有具体原因的可回查证据。两个版本有 3 组同案例配对。这组数字用于复现方法。真实任务上的归因质量和业务达成率需要使用独立标注的实际轨迹测量。
