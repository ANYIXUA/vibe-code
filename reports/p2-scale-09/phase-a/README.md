# P2-Scale-09A 离线诊断交付

入口：[根因分析报告](根因分析报告.md) · [建议修复方案](建议修复方案.md)。

用户要求的机器可读交付：

- [failure-attribution.json](failure-attribution.json)：160 案、320 次运行的独立首因与全部证据层。
- [paired-instability-analysis.json](paired-instability-analysis.json)：34 条单 Pass 逐案请求、工具、Observation、Verifier 与最终输出比较。
- [root-cause-ranking.json](root-cause-ranking.json)：去重影响数、轨迹证据、建议层、风险和回归方案。

审阅导航：[逐案归因索引](逐案归因索引.md) · [双跑逐案比较](双跑逐案比较.md) · [代码证据位置](source-evidence.json)。

验收：[acceptance.json](acceptance.json) · [历史保护结果](preservation-verification.json) · [保护前摘要](protected-inputs-before.json) · [保护后摘要](protected-inputs-after.json)。

共同首因口径：106 条双未 Pass 先分别归因；两轮不同类的 51 案保留 J，并记录已确认的逐轮原因。诊断锚点分布和每轮敏感性单列，不能替代共同根因。20 条双 Pass 的失败首因为 null。排名以至少一轮非 Pass 首因的去重案例为单位，各问题可重叠，不是预期可提升的 Pass 数。

`review-dossier.json` 是原始归档的只读投影；`claim-evidence.json` 是冻结解析器/声明检查器的纯函数观察结果。跨度探针仅扩展临时 claim.text 中的非断言前缀，不改答案、调用、Observation、源码或历史分数；不据此签发新的 Pass。

本阶段脚本不执行 Agent、不读取凭据、不加载 Holdout，进程内网络连接入口被禁用。源文件与历史只读；所有新文件均在本目录。未修改模型、Prompt、Runtime、Fixture、Verifier、评分器，未提交或推送。

已经执行的离线生成顺序（均为本地脚本，无模型请求）：

```powershell
D:\anaconda3\python.exe reports/p2-scale-09/phase-a/audit_support.py snapshot
D:\anaconda3\python.exe reports/p2-scale-09/phase-a/audit_support.py extract
D:\anaconda3\envs\dev\python.exe reports/p2-scale-09/phase-a/signals.py
D:\anaconda3\envs\dev\python.exe reports/p2-scale-09/phase-a/derive_analysis.py
D:\anaconda3\envs\dev\python.exe reports/p2-scale-09/phase-a/paired_analysis.py
D:\anaconda3\envs\dev\python.exe reports/p2-scale-09/phase-a/render_reports.py
D:\anaconda3\python.exe reports/p2-scale-09/phase-a/audit_support.py verify
D:\anaconda3\envs\dev\python.exe reports/p2-scale-09/phase-a/verify_analysis.py
```

首次 snapshot 禁止覆盖既有前摘要。其余脚本只更新本阶段派生报告；不会覆盖 Scale-08。本地探针 Python 3.13.15 与原冻结运行的 Python 3.14.7 不同，因此只声明纯函数和归档核对结果，不声明完整 Runtime 原环境复跑。

阶段状态：交付后停止，等待用户决定下一阶段；没有启动修复、模型调用或 Holdout。
