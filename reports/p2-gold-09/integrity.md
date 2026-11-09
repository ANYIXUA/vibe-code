# 数据完整性和 SHA-256

当前分支 codex/p2-gold-02-static-repair，HEAD bea6ca229129652f139e30c14a86dc6943f59261，与 Gold-06 version-manifest 和 25 个关联 CLI 运行的 provenance 一致。进入时已跟踪修改仅 docs/evals/reviews/p2_gold_02_batch02.pending.jsonl，当前字节与冻结版本清单一致。reports 中原报告在进入时已未跟踪。

| 原 SHA-256 清单 | 核验条目 | 不匹配 |
| --- | ---: | ---: |
| [trace-sha256.txt](../p2-gold-03/trace-sha256.txt) | 9 | 0 |
| [p2_gold_04_batch01.sha256](../../docs/evals/reviews/p2_gold_04_batch01.sha256) | 48 | 0 |
| [evidence.sha256](../p2-gold-06/evidence.sha256) | 40 | 0 |
| [evidence.sha256](../p2-gold-08/evidence.sha256) | 168 | 0 |

清单合计 265 条校验，存在跨清单重复路径。详见 [逐条核验记录](integrity.json)。

- 冻结快照原字节 SHA-256 为 66d8b71fa64be37d46767a2c34ee2debe93e6045e702b5a0edbb186a79933aef，与快照摘要文件及版本清单相同。两份 Catalog 和两份审核 JSONL 的原字节均匹配。44 条当前审核记录中逐案按 Revision、Event Seq 取有效行，30 条摘要、Case、Fixture、规范化待审 Rubric 及原审核行均匹配。当前人审字段仍为空。
- Gold-03 冻结清单和 Gold-04 所列历史 Git blob 用绑定 commit 原字节校验，共 30 条含重复校验。Gold-03 旧摘要域与 Gold-06 新摘要域分别验算。Gold-07 报告中列出的五案 Trace 摘要均匹配。
- 25 条 Batch02 原始 Trace 投影与对应 CLI Trace 完全相等。五份选中 Catalog 原字节绑定到各自 evaluation.json，案例内容等于冻结 Catalog 中原条目。核对 20 条 Gold-08 轨迹的 86 个 HTTP 交换，逐案重提工具动作并比对历史评分，35 项关键证据断言通过。
- 015 错窗文件原字节摘要匹配，JSON 语法因已归档的异常而截断。字节匹配和内容完整性分别报告。
- 开始和交付前对 302 份既有报告、评测文档与候选文件比对原始字节，并比较 HEAD 及已跟踪 diff。Gold-09 交付文件另有 [SHA-256 清单](delivery.sha256)。
