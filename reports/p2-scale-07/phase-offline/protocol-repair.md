# 模型协议解析缺陷与离线修复

Scale-05 和 Scale-06 的网关复用了 ModelGateway.chat_with_tools。历史解析器先尝试 JSON 反序列化，再在失败时把整个正文当作普通终答。这将破损的结构化决策标成 MODEL_DIRECT_ANSWER，同时丢弃结构化 tool_claims 和决策证据引用。逐字自动合同因此可能匹配到决策元数据。原始模型输出和历史评分保持归档状态。

| Scale-06 案例 | 原始 HTTP | finish_reason | 历史合同结果 | RED | GREEN |
| --- | --- | --- | --- | --- | --- |
| dev-s02-079 | exchange-00458 | stop | Pass | 错误地接受 | ModelProtocolError |
| dev-s02-083 | exchange-00481 | length | Fail | 错误地接受 | ModelProtocolError |
| dev-s02-123 | exchange-00656 | length | Pass | 错误地接受 | ModelProtocolError |

修复后，若反序列化失败且对象首字段是现有 Agent 决策字段，解析器发出 ModelProtocolError，由已有的 Runtime 协议纠正路径处理。该判定使用正文和既有字段集合，覆盖了 finish_reason=stop 的已观测破损回包。有效 JSON 继续走原有字段和工具声明验证。原生工具调用优先，普通文本保持直接回答语义。已定位的 39 个历史破损终答均以 action 字段开始。结构化字段名尚未完整生成、被其他内容包裹的形态不在此次实证覆盖范围。

[原始回包测试](test_protocol_repair.py) · [修复前 RED](protocol-red-venv.log) · [修复后 GREEN](protocol-green-cmd.log) · [全量扫描与原始证据](migration.json)
