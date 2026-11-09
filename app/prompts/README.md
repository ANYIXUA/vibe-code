# 当前 Agent 提示词

本目录是 `dynamic-agent-v1` 主循环使用的提示词来源。

| 文件 | 用途 |
| --- | --- |
| `agent_system.md` | 核心角色、工具使用、证据与回答要求 |
| `turn_budget.md` | 每轮预算提示的格式模板 |
| `exploration.md` | 探索轮次的补充指令 |
| `finalization.md` | 收尾轮次的补充指令 |

`__init__.py` 用标准库按包资源路径加载 UTF-8 文本，文件缺失、内容为空或预算模板变量非法时在导入阶段报错。模板在每个进程中加载一次，修改文件后需重启 API 与 Worker 进程生效。Docker 的现有 `COPY . .` 会包含本目录。

文案文件不添加会被发送给模型的标题或维护说明。加载时只移除文件末尾的换行，其他空白会保留。预算模板使用 Python 命名占位符：`turn`、`max_turns`、`turn_limit`、`no_progress_count`、`finalization_reason`；新增字面量花括号需写成 `{{` 和 `}}`。

预算计算、收尾判断、消息角色和工具调用协议由运行代码管理。工具描述继续与工具定义放在一起；一句话的验证失败反馈保留在原调用处。`codeagent_mcp_tools.AGENT_CORE_SYSTEM_PROMPT` 是历史兼容常量，没有接入当前主循环，修改它不会改变当前任务的系统提示词。

恢复任务继续使用检查点 `messages` 中已保存的系统正文，不会被新版 `agent_system.md` 覆盖。每轮预算提示仍根据当前进程的模板和恢复后收紧的预算重新组装，与提取前的规则一致。

含明确工具执行声明的最终答复使用带 `tool_claims` 的 JSON finish 协议；Runtime 只展示 `final_answer`。普通无执行声明的回答仍支持纯文本。每轮提示明确该协议是旧存档纯文本规则的例外；缺少绑定时，Verifier 反馈说明声明字段，让模型补绑定或改正断言。工具执行仍使用原生 `tool_calls`。

`tests/fixtures/codeagent_prompt_messages.json` 记录本次提取前探索、收尾和验证反馈场景实际发送的消息，是回归基准，不是运行模板。修改提示词时应检查消息差异，并在确认行为变化后同步维护该预期数据。

```text
python -m pytest tests/test_codeagent_prompts.py tests/test_codeagent_dynamic_loop.py tests/test_codeagent_adaptive_budget.py tests/test_codeagent_durable_execution.py
```
