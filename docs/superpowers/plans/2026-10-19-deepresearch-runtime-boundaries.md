# AgentRuntime / DeepResearch 边界修复计划

> 执行方式：按用户要求在当前工作区直接实施，使用 executing-plans 和 test-driven-development；不提交、不推送、不覆盖既有修改。

**Goal:** 保持一个顶层生命周期，补齐可信调用追踪与研究检索截止时间，验证取消、重放和恢复边界。

**Architecture:** 保留 dynamic-agent-v1、ToolPolicyGateway、ToolCallLedger 和无持久化 Checkpointer 的研究子图。复用已有内部模型调用上下文运输身份和预算，不新增数据库表、独立研究执行记录或任务管理器。

**Tech Stack:** Python / FastAPI / SQLAlchemy / MCP stdio / LangGraph / pytest。

**Spec:** 用户本轮粘贴需求（附件 70b97778-5f7f-4d01-b771-9ee768d1923f）。

## 全局约束与基线

- 当前 main 已有大量未提交修改；本轮开始时 app/tests 的已跟踪文件副本保存在 `D:/Temp/vibe-deepresearch-20261019-baseline`。
- 不修改数据库结构、公开工具入参、workflow_status 或当前 Checkpoint 格式。
- 保留 CAS、Lease、Fencing、审计、取消安全点和已完成 Ledger 的重放行为。
- 证据不足/冲突、RAG 降级、工具执行失败分别表达；没有研究中间轮次恢复能力。

## Review Focus

- 模型注入租户/调用编号/内部元数据，必须在公开 Schema 边界被拒绝。
- 客户端排队和启动消耗截止时间，服务端不得扩展预算或继续后续研究轮次。
- 同步 I/O 迟到返回：不得提交成功研究结果或恢复已取消父任务。
- 工具终态重放不重扣预算、不重复审计；旧认领不能覆盖接管后的结果。
- 无父任务的独立检索保持兼容；合法旧内部预算上下文仍可接收。

## Task 1：可信身份与研究追踪

文件：`model_governance.py`、`codeagent_tool_gateway.py`、`deepresearch_retrieval.py`、`rag_knowledge_client.py`，新增 `tests/test_deepresearch_runtime_boundaries.py`。

- [x] 先用真实 Gateway → MCP handler → StateGraph → RAG transport 测试证明父任务身份丢失，并测试模型参数注入被拒绝。
- [x] 在已有内部上下文中增加可选 tenant_id、tool_call_id、permission_tags；Gateway 从验证后的 ToolCallContext 绑定，MCP 只运输内部元数据。
- [x] 研究执行日志仅记录调用标识；外部 RAG 从可信上下文取租户与标签；无上下文时保留独立检索配置。
- [x] 验证终态 Ledger 重放、业务质量不足与 RAG 降级不改变父任务生命周期。

## Task 2：共享截止时间与失败分类

文件：`codeagent_mcp_client.py`、`app/mcp/codeagent_server.py`、`codeagent_mcp_tools.py`、`deepresearch_retrieval.py`、`rag_knowledge_client.py`，测试 `test_deepresearch_runtime_boundaries.py`、`test_codeagent_mcp_cancellation.py`。

- [x] 先复现第三轮检索超过截止时间仍成功、HTTP 未收紧 timeout、内部检索 ValueError 被误标为调用参数错误。
- [x] 复用内部 MCP deadline 字段传递 min(Runtime 剩余时间, MCP 调用预算)，覆盖研究工具；启动/排队也计入预算。
- [x] 检索节点前后检查截止时间；HTTP timeout 收紧至剩余时间；超时和内部检索异常返回结构化工具失败，不伪造质量结果。
- [x] 测试 MCP 超时隔离和迟到结果，以及独立调用/公开 JSON Schema 兼容性。

## Task 3：恢复验证和交付

- [x] 通过真实 Runtime、Ledger、Checkpoint 覆盖取消迟到结果、第三轮中断后的整次重检、Worker 重试和旧认领结果隔离。
- [x] 运行用户指定六个测试文件、所有新增/修改的测试，以及全量 pytest。
- [x] 对本轮基线审查 diff，保留既有修改；输出审计依据、文件清单、Mermaid、测试结果、限制和面试素材。

## 执行记录

- 已确认：DeepResearch 不写任务表；graph.compile() 未设置 checkpointer。既有 Gateway 在工具 I/O 前后校验任务执行权，Runtime 有取消安全点和严格版本化 Checkpoint。
- 已确认：MCP 预算上下文只有 task_id/claim 等，未包含租户和 tool_call_id；RAG 使用全局配置身份；研究子图不消费 MCP 调用截止时间。
- 已修复：可信身份贯通 Gateway、MCP、研究与 RAG；研究及 MCP 启动共享截止时间；参数错误、研究执行错误、证据不足和已知降级分别表达；同步研究移出协议事件循环，追踪日志输出到 stderr。
- 最终验证（2026-10-20）：指定六组 69 passed；新增边界测试 27 passed；全量 1006 passed、4 skipped、0 failed；`git diff --check` 通过。
- 4 项跳过来自 Docker engine 不可用和 Windows 平台限制。PostgreSQL/Redis 独立服务脚本、真实外部 RAG 和模型提供方未验证。同步检索仍为协作取消，没有研究轮次精确恢复。
- 独立审查子代理因额度限制未完成，已执行本轮基线 diff 自查。没有暂存、提交或推送。
- 完整交付：[审计、修改清单、Mermaid、测试和面试素材](D:/AgentAIProgect/vibe-code/docs/deepresearch-runtime-boundaries-2026-10-20.md)。
