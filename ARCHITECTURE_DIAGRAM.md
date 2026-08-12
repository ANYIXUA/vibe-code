# CodeAgent 混合 Agent Runtime 架构图

```mermaid
flowchart TB
  user["用户 / Console"] --> api["FastAPI API<br/>JWT / tenant / permission tags"]
  api --> pg["PostgreSQL<br/>tasks / events / tool ledger<br/>checkpoints / audit outbox"]
  api --> queue["Redis Streams<br/>queue / retry / recovery / DLQ"]
  queue --> worker["Worker"]
  worker --> runtime["AgentRuntime<br/>dynamic-agent-v1 only"]
  runtime --> model["Model Gateway<br/>structured call_tool / finish"]
  model --> runtime
  runtime --> context["Context budget<br/>turn / deadline / observation bounds"]
  runtime --> gateway["ToolPolicyGateway<br/>schema / boundary / RBAC<br/>risk allow / ask / deny"]
  gateway --> ledger["ToolCallLedger<br/>canonical call id / CAS states"]
  gateway --> outbox["AuditOutbox<br/>async batch publish"]
  ledger --> pg
  outbox --> pg

  gateway -->|"ask"| checkpoint["Checkpoint + waiting_confirmation"]
  checkpoint --> pg
  checkpoint --> confirm["One-time confirmation<br/>approve / reject"]
  confirm --> api
  confirm --> queue

  gateway -->|"allow / approved"| mcpClient["MCP Client<br/>only execution boundary"]
  mcpClient --> mcpServer["stdio MCP Server<br/>registry / result bounds"]
  mcpServer --> readonly["Read-only tools<br/>RAG / DeepResearch / index<br/>logs / tickets / readonly SQL"]
  mcpServer --> coding["Coding tools<br/>read / patch / diff / test / build"]
  coding --> boundary["Workspace boundary<br/>path / link / TOCTOU checks"]
  boundary --> sandbox["Sandbox<br/>no network / non-root / read-only rootfs<br/>caps dropped / resource limits"]

  readonly --> observation["Redacted bounded Observation"]
  sandbox --> observation
  observation --> runtime
  runtime --> verifier["Verifier<br/>facts / citations<br/>patch -> diff -> test/build"]
  verifier -->|"needs evidence"| runtime
  verifier -->|"accepted"| answer["answer_generated / completed"]
  answer --> pg
  pg --> websocket["Persisted WebSocket replay / follow"]
  websocket --> user

  worker --> metrics["Prometheus / Grafana / Alertmanager"]
  gateway --> metrics
  mcpClient --> metrics
```

## 状态边界

```mermaid
stateDiagram-v2
  [*] --> received
  received --> denied: policy deny
  received --> waiting_confirmation: policy ask
  received --> executing: policy allow
  waiting_confirmation --> approved: valid approve token
  waiting_confirmation --> canceled: valid reject token
  approved --> executing: checkpoint resume
  executing --> succeeded: bounded MCP result
  executing --> failed: tool error / timeout
  denied --> [*]
  canceled --> [*]
  succeeded --> [*]
  failed --> [*]
```

`waiting_confirmation` 是持久化暂停态，不是异常重试态。`20260716_0005` 只把新任务默认版本改为 `dynamic-agent-v1`，`20260716_0006` 将任务 query 存储上限扩为 4000；旧版本任务不会被重写，并在新 Runtime 中 fail closed。
