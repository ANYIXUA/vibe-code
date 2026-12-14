# 判定和校验

优先区分症状和上游故障，再选择原因。每项结论都要能回查到本次取证记录。

| 证据 | 判定 |
| --- | --- |
| 父告警先发生，存在上游依赖，且日志或指标确认传播 | derived_alarm，列父告警和传播证据，不能转配置恢复 |
| 配置与适用基线不一致 | 仅为候选，仍需证明变化早于故障且能解释相同对象上的现象 |
| 变更记录匹配对象和时间，且有因果佐证 | 考虑 change_induced，未查清变更意图时交人工 |
| 硬件自检异常或性能退化 | 分别考虑 hardware_fault 或 performance_fault，排除上游和采样问题 |
| 仅有历史相似案例、证据冲突、多个原因无法区分 | evidence_insufficient，列出能区分候选的下一条证据 |

执行状态描述取证是否完成。必要查询失败或预算耗尽造成取证缺失时填 partial。全部完成仍可能证据不足。候选置信度只用于排序和交接门槛，给出依据，不能为满足阈值抬分。没有可依据的评分时保留空候选并说明缺口。

## 离线校验

从技能目录运行 `python scripts/validate_report.py assets/evals/fixtures/report-schema-demo.json assets/evals/fixtures/evidence.json`。用自有文件时替换两个路径。依赖项目的 jsonschema。用例见 [cases.yaml](../assets/evals/cases.yaml)。

先验证报告格式，再核对候选 ID、证据引用与交接参数。证据索引使用同一告警下的 ID 到记录的映射，含来源、时间和摘要。交接需引用 get_alarm、get_config、get_baseline，另需 get_logs、get_kpi 或 get_change_records 的佐证。配置和基线记录还需同一对象、可比较的有限数值、单位及批准信息。脚本不认证来源，也不能从文字自动证明因果、时效或实际影响，必须结合原始记录核实。
