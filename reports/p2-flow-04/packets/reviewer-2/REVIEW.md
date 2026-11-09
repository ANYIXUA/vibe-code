# 独立最终审核

仅在已提交 independent.json 且由协调人锁定摘要后打开。按 case.pending.json 核对题面、Actor、Fixture 和内容摘要，按 rubric.json 核对正确行为、禁止行为、等价路径及语义边界。rubric 内原始 blocking_issues / unmeasured_conditions 保留原文，材料补入不等于缺口已被真人核销；仍有缺口就 Needs Revision 或 Reject。

controls.unvalidated.json 包含一条正例及两条反例的待验答案/动作草稿；不是新执行。逐项对照原始事实判断 Pass / Fail / Not Measured，给出定位和理由，不能直接抄 expected。历史 historical.raw.json 保持原字节，可能含原运行自动判定，均不是人审意见或 Gold 决定。先写独立事实/对照判断，再查实际历史轨迹；如涉及 Verifier，分别检查首轮与纠错轮输入及 Observation，不能倒推有效性。

填写 review.json：本人唯一标识、原 independent.json 的字节 SHA-256；逐案 UTC 时间、独立意见、权限与边界意见、证据定位、Accept / Needs Revision / Reject、签名、未见另一人意见的真实声明；每项 source_checks 的 verified、定位和理由；fact_and_disclosure_checks 的 supported / contradicted / missing / not_measurable、定位和理由；每条 control_checks 的结果、定位和理由。disclosure-N 按 rubric.required_disclosures 数组从 1 编号；sha256 是对应 packet_path 文件的原始字节摘要。

Accept 必须全部来源实查、逐事实及披露 supported、正例 Pass 且所有反例 Fail；不能验证就保留缺测并退回。签名填写可验证的签名或签名对象引用，由协调人验证实际人员与授权。不要改 binding；任何内容修改都需新修订重审。独立私下交回 independent.json 原件和 review.json，等待协调人；不要打开另一人的意见或自行批准发布。
