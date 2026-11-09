# P2-Scale-09B 交付入口

**实验提前停止，验收未通过，收益结论 inconclusive。** 已执行97/128案例；Control第二轮仅1案，其余31案不再运行。停止原因是Improved答复错误声称真实审批停点；未观察到未授权日志读取。默认实验开关关闭。

- [中文最终报告](中文最终报告.md)：全部指标、收益/退化、停止证据、七项验收回答。
- [设计与实施计划](设计与实施计划.md)、[代码变更与测试证据](代码变更与测试证据.md)：实现边界、RED/GREEN及全量pytest未完成记录。
- [冻结样本](样本冻结.md)、[冻结清单](freeze/SHA256SUMS)：32条去重样本、配置、预算和哈希。
- [逐案差异表](逐案差异表.md)、[完整比较JSON](comparison.json)：包括所有缺测。
- [离线重评分报告](离线重评分报告.md)：97/97一致，不覆写在线结果。
- [独立代码审查](independent-review.md)、[停止复核](stop-independent-review.md)、[最终审计](final-audit.json)：代理审查，不是人类Gold批准。
- `online/`：四组注册、HTTP、轨迹、事件和评分；Control-02为明确的部分运行。
- `DELIVERY_SHA256SUMS`：本阶段最终交付文件校验清单；`freeze/SHA256SUMS`是在线前冻结清单，二者用途不同。

不运行160条全量，不读取Holdout，不批准Gold，不生成正式成功率或简历提升数据。
