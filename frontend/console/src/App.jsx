import { useEffect, useMemo, useRef, useState } from "react";

const DEFAULT_QUERY = "接口 /api/v1/code-agent/tasks 报错 422，帮我排查并说明上线风险。";
const RECENT_TASKS_KEY = "codeagent.recentTasks";

const FALLBACK_AGENTS = [
  {
    name: "general",
    description: "通用工程助手，适合代码、文档和普通排障问题。",
    tools: {
      search_code: { action: "allow", domain: "code_docs", reason: "fallback local profile" },
      api_doc_search: { action: "allow", domain: "code_docs", reason: "fallback local profile" },
      log_query: { action: "ask", domain: "runtime", reason: "fallback local profile" },
      readonly_sql_query: { action: "ask", domain: "database", reason: "fallback local profile" },
    },
  },
];

const DIAGNOSTICS = [
  { id: "tools", label: "工具注册表", method: "GET", path: "/api/v1/code-agent/tools", domain: "code_docs" },
  { id: "llm", label: "模型状态", method: "GET", path: "/api/v1/code-agent/llm/status", domain: "runtime" },
  { id: "code_index", label: "代码索引", method: "GET", path: "/api/v1/code-agent/code-index/summary", domain: "code_docs" },
  { id: "api_routes", label: "API 路由", method: "GET", path: "/api/v1/code-agent/code-index/api-routes", domain: "code_docs" },
  { id: "intent", label: "意图预览", method: "POST", path: "/api/v1/code-agent/intent/preview", domain: "code_docs" },
];

function selectedAgentName(agentName) {
  return agentName || "general";
}

function safeJson(value) {
  return JSON.stringify(value || {}, null, 2);
}

function loadRecentTasks() {
  try {
    return JSON.parse(localStorage.getItem(RECENT_TASKS_KEY) || "[]");
  } catch {
    return [];
  }
}

function getToolAction(access) {
  if (!access) {
    return "deny";
  }
  if (typeof access === "string") {
    return access;
  }
  return access.action || "deny";
}

function getToolDomain(access) {
  if (!access || typeof access === "string") {
    return "unknown";
  }
  return access.domain || "unknown";
}

function getToolReason(access) {
  if (!access || typeof access === "string") {
    return "";
  }
  return access.reason || "";
}

function eventKey(item, index) {
  return `${item.event || "event"}-${item.sequence || index}-${index}`;
}

function lastMatchingEvent(events, eventName) {
  return [...events].reverse().find((item) => item.event === eventName) || null;
}

export default function App() {
  const [health, setHealth] = useState({ text: "Checking", state: "" });
  const [auth, setAuth] = useState({ token: "", user: null, state: "signed_out", pill: "未登录" });
  const [credentials, setCredentials] = useState({ username: "admin", password: "admin123456" });
  const [roleSummary, setRoleSummary] = useState(null);
  const [agents, setAgents] = useState(FALLBACK_AGENTS);
  const [agentName, setAgentName] = useState("general");
  const [query, setQuery] = useState(DEFAULT_QUERY);
  const [events, setEvents] = useState([]);
  const [output, setOutput] = useState({});
  const [activeTask, setActiveTask] = useState(null);
  const [recentTasks, setRecentTasks] = useState(() => loadRecentTasks());
  const [streamState, setStreamState] = useState({ text: "Idle", state: "idle" });
  const [diagnostics, setDiagnostics] = useState({});
  const activeStream = useRef(null);

  const activeAgent = useMemo(
    () => agents.find((agent) => agent.name === selectedAgentName(agentName)) || agents[0] || FALLBACK_AGENTS[0],
    [agents, agentName],
  );

  const activeTools = useMemo(() => Object.entries(activeAgent.tools || {}).filter(([tool]) => tool !== "*"), [activeAgent]);
  const allowedDomains = useMemo(() => new Set(roleSummary?.domains || []), [roleSummary]);
  const contextEvent = useMemo(() => lastMatchingEvent(events, "context_retrieved"), [events]);
  const completedEvent = useMemo(() => lastMatchingEvent(events, "completed"), [events]);
  const finalAnswerEvent = useMemo(() => lastMatchingEvent(events, "answer_generated"), [events]);
  const finalResult = completedEvent?.result || output || {};
  const researchEvidence = finalResult.research_evidence || [];
  const toolResults = finalResult.tool_results || [];

  useEffect(() => {
    checkHealth();
    return () => cancelActiveStream();
  }, []);

  async function request(path, options = {}, tokenOverride = "") {
    const headers = {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    };
    const token = tokenOverride || auth.token;
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    const response = await fetch(path, { ...options, headers });
    const text = await response.text();
    const body = text ? JSON.parse(text) : {};
    if (!response.ok) {
      throw new Error(body.detail || JSON.stringify(body));
    }
    return body;
  }

  async function checkHealth() {
    try {
      const body = await request("/api/v1/health", { method: "GET" });
      setHealth({ text: body.status || "ok", state: "ok" });
    } catch {
      setHealth({ text: "Unavailable", state: "error" });
    }
  }

  async function loadCurrentUser(token) {
    const user = await request("/api/v1/auth/me", { method: "GET" }, token);
    setAuth((current) => ({ ...current, user, state: "signed_in", pill: "已登录" }));
    return user;
  }

  async function loadAgentProfiles(token) {
    const body = await request("/api/v1/code-agent/agents", { method: "GET" }, token);
    const nextAgents = body.agents?.length ? body.agents : FALLBACK_AGENTS;
    setAgents(nextAgents);
    setRoleSummary(body.role || null);
    setAgentName(body.default_agent || nextAgents[0]?.name || "general");
    appendEvent({
      event: "agent_profiles_loaded",
      stage: "rbac",
      message: `已按 ${body.role?.name || "unknown"} 角色加载 ${nextAgents.length} 个可用 Agent。`,
      role: body.role,
    });
    return body;
  }

  async function handleLogin(event) {
    event.preventDefault();
    try {
      setAuth((current) => ({ ...current, state: "signing_in", pill: "登录中" }));
      const body = await request("/api/v1/auth/login", {
        method: "POST",
        body: JSON.stringify(credentials),
      });
      setAuth({ token: body.access_token, user: null, state: "signed_in", pill: "已登录" });
      const user = await loadCurrentUser(body.access_token);
      const profileResponse = await loadAgentProfiles(body.access_token);
      setOutput({ user, agents: profileResponse.agents, role: profileResponse.role });
    } catch (error) {
      setAuth((current) => ({ ...current, state: "error", pill: "登录失败" }));
      setOutput({ error: String(error.message || error) });
    }
  }

  function saveRecentTask(task) {
    setRecentTasks((current) => {
      const next = [task, ...current.filter((item) => item.task_id !== task.task_id)].slice(0, 8);
      localStorage.setItem(RECENT_TASKS_KEY, JSON.stringify(next));
      return next;
    });
  }

  async function queueTask(event) {
    event.preventDefault();
    if (!auth.token) {
      setOutput({ error: "请先登录，再提交 CodeAgent 任务。" });
      return;
    }
    try {
      const agent = selectedAgentName(agentName);
      const body = await request("/api/v1/code-agent/tasks", {
        method: "POST",
        body: JSON.stringify({ query, agent }),
      });
      const task = body.task || {};
      setActiveTask(task);
      setEvents([]);
      setOutput(body);
      saveRecentTask({
        task_id: task.task_id,
        query,
        agent,
        status: task.status || "queued",
        created_at: task.created_at || new Date().toISOString(),
      });
      appendEvent({
        event: "task_queued",
        stage: "queue",
        message: `任务已提交，正在追踪 ${agent} 的真实事件流。`,
        task_id: task.task_id,
      });
      if (task.task_id) {
        autoStartTaskStream(task.task_id, auth.token);
      }
    } catch (error) {
      setOutput({ error: String(error.message || error) });
      setStreamState({ text: "Rejected", state: "error" });
    }
  }

  function autoStartTaskStream(taskId, token) {
    cancelActiveStream();
    setStreamState({ text: "Streaming", state: "running" });
    activeStream.current = new AbortController();
    streamSse(`/api/v1/code-agent/tasks/${taskId}/events/stream`, token || auth.token, activeStream.current.signal).catch(
      handleStreamError,
    );
  }

  function replayRecentTask(task) {
    if (!auth.token) {
      setOutput({ error: "请先登录，再回放任务事件。" });
      return;
    }
    setActiveTask({ task_id: task.task_id, query: task.query, agent: task.agent, status: task.status });
    setEvents([]);
    autoStartTaskStream(task.task_id, auth.token);
  }

  async function streamSse(path, token, signal) {
    const response = await fetch(path, {
      headers: { Authorization: `Bearer ${token}` },
      signal,
    });
    if (!response.ok || !response.body) {
      const text = await response.text();
      throw new Error(text || `Stream failed with status ${response.status}`);
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() || "";
      parts.forEach(handleSseChunk);
    }
    if (buffer.trim()) {
      handleSseChunk(buffer);
    }
    if (activeStream.current) {
      setStreamState({ text: "Completed", state: "ok" });
      finishActiveStream();
    }
  }

  function handleSseChunk(chunk) {
    const dataLine = chunk.split("\n").find((line) => line.startsWith("data: "));
    if (!dataLine) {
      return;
    }
    const payload = JSON.parse(dataLine.slice(6));
    appendEvent(payload);
    if (payload.event === "answer_generated") {
      setOutput({ final_answer: payload.final_answer });
    }
    if (payload.event === "completed") {
      setOutput(payload.result || payload);
      setStreamState({ text: "Completed", state: "ok" });
      finishActiveStream();
      updateRecentTaskStatus(payload.result?.status || "completed");
    }
    if (payload.event === "failed") {
      setOutput(payload);
      setStreamState({ text: "Failed", state: "error" });
      finishActiveStream();
      updateRecentTaskStatus("failed");
    }
  }

  function updateRecentTaskStatus(status) {
    if (!activeTask?.task_id) {
      return;
    }
    setRecentTasks((current) => {
      const next = current.map((task) => (task.task_id === activeTask.task_id ? { ...task, status } : task));
      localStorage.setItem(RECENT_TASKS_KEY, JSON.stringify(next));
      return next;
    });
  }

  function handleStreamError(error) {
    if (!activeStream.current) {
      return;
    }
    appendEvent({
      event: "connection_error",
      stage: "sse",
      message: String(error.message || error || "SSE connection failed."),
    });
    setStreamState({ text: "Interrupted", state: "error" });
    finishActiveStream();
  }

  function cancelActiveStream() {
    if (activeStream.current) {
      activeStream.current.abort();
      activeStream.current = null;
    }
  }

  function finishActiveStream() {
    activeStream.current = null;
  }

  function appendEvent(payload) {
    setEvents((current) => [...current, payload]);
  }

  async function runDiagnostic(item) {
    if (!auth.token) {
      setDiagnostics((current) => ({ ...current, [item.id]: { error: "请先登录。" } }));
      return;
    }
    if (!isDomainAllowed(item.domain)) {
      setDiagnostics((current) => ({ ...current, [item.id]: { error: "当前角色无权访问该能力域。" } }));
      return;
    }
    try {
      const options =
        item.method === "POST"
          ? { method: "POST", body: JSON.stringify({ query, top_k: 5 }) }
          : { method: "GET" };
      const result = await request(item.path, options);
      setDiagnostics((current) => ({ ...current, [item.id]: result }));
      setOutput(result);
    } catch (error) {
      setDiagnostics((current) => ({ ...current, [item.id]: { error: String(error.message || error) } }));
    }
  }

  function isDomainAllowed(domain) {
    if (!roleSummary) {
      return false;
    }
    return allowedDomains.has(domain) || roleSummary.name === "admin";
  }

  return (
    <main className="shell">
      <header className="topbar">
        <div>
          <p className="eyebrow">CodeAgent Workbench</p>
          <h1>CodeAgent 研发排障工作台</h1>
          <p className="subtitle">用真实角色权限提交任务、追踪 SSE 事件、审阅 DeepResearch 证据和工具调用。</p>
        </div>
        <div className="topbar-actions">
          <a className="progress-link" href="/console/progress.html">
            项目进展
          </a>
          <span className={`status ${health.state}`}>{health.text}</span>
          <button type="button" className="icon-button" title="刷新健康状态" onClick={checkHealth}>
            ↻
          </button>
        </div>
      </header>

      <section className="layout">
        <aside className="sidebar">
          <section className="panel compact">
            <div className="section-heading">
              <h2>身份与角色</h2>
              <span className={`pill ${auth.state === "signed_in" ? "ok" : auth.state === "error" ? "danger" : ""}`}>
                {auth.pill}
              </span>
            </div>
            <form className="stack" onSubmit={handleLogin}>
              <label htmlFor="username">用户名</label>
              <input
                id="username"
                value={credentials.username}
                autoComplete="username"
                onChange={(event) => setCredentials({ ...credentials, username: event.target.value })}
              />
              <label htmlFor="password">密码</label>
              <input
                id="password"
                type="password"
                value={credentials.password}
                autoComplete="current-password"
                onChange={(event) => setCredentials({ ...credentials, password: event.target.value })}
              />
              <button type="submit">登录并加载权限</button>
            </form>
            <div className="identity-box">
              <strong>{auth.user?.username || "未登录用户"}</strong>
              <span>{roleSummary?.name || auth.user?.role || "未加载角色"}</span>
              <small>{roleSummary?.description || "登录后从后端读取真实 RBAC 角色。"}</small>
            </div>
            <div className="domain-list">
              {(roleSummary?.domains || []).map((domain) => (
                <span className="domain-chip" key={domain}>
                  {domain}
                </span>
              ))}
            </div>
          </section>

          <section className="panel compact">
            <h2>任务入口</h2>
            <form className="task-form" onSubmit={queueTask}>
              <label htmlFor="agent-select">Agent Profile</label>
              <select id="agent-select" value={agentName} onChange={(event) => setAgentName(event.target.value)}>
                {agents.map((agent) => (
                  <option value={agent.name} key={agent.name}>
                    {agent.name}
                  </option>
                ))}
              </select>
              <p className="muted">{activeAgent.description || "该角色暂无 Agent 说明。"}</p>

              <label htmlFor="query">工程问题</label>
              <textarea id="query" rows="7" value={query} onChange={(event) => setQuery(event.target.value)} />
              <button type="submit" disabled={!auth.token || health.state === "error"}>
                提交并自动追踪
              </button>
            </form>
          </section>

          <section className="panel compact">
            <h2>最近任务</h2>
            <div className="recent-list">
              {recentTasks.length === 0 ? <p className="muted">提交任务后会保留最近 8 条本地记录。</p> : null}
              {recentTasks.map((task) => (
                <button type="button" className="recent-item" key={task.task_id} onClick={() => replayRecentTask(task)}>
                  <strong>{task.query}</strong>
                  <span>{task.agent} · {task.status || "queued"}</span>
                </button>
              ))}
            </div>
          </section>
        </aside>

        <section className="workbench">
          <section className="panel task-panel">
            <div className="section-heading">
              <div>
                <h2>当前任务</h2>
                <p className="muted">
                  {activeTask?.task_id ? `Task ${activeTask.task_id}` : "提交任务后自动连接真实事件流。"}
                </p>
              </div>
              <span className={`stream-state ${streamState.state}`}>{streamState.text}</span>
            </div>
            <div className="evidence-grid">
              <MetricCard label="事件数" value={events.length} note="已接收 SSE payload" />
              <MetricCard label="research_rounds" value={contextEvent?.research_rounds || finalResult.research_rounds || "-"} note="DeepResearch 检索轮次" />
              <MetricCard
                label="evidence_score"
                value={Number(contextEvent?.evidence_score ?? finalResult.evidence_score ?? 0).toFixed(2)}
                note={contextEvent?.retrieval_quality?.status || finalResult.retrieval_quality?.status || "等待检索"}
              />
            </div>
          </section>

          <section className="split">
            <section className="panel timeline-panel">
              <div className="section-heading">
                <h2>事件时间线</h2>
                <button type="button" className="icon-button" title="清空事件" onClick={() => setEvents([])}>
                  ×
                </button>
              </div>
              <ol className="timeline">
                {events.map((item, index) => (
                  <TimelineItem payload={item} key={eventKey(item, index)} />
                ))}
              </ol>
            </section>

            <section className="panel">
              <div className="section-heading">
                <h2>DeepResearch 证据</h2>
                <span className="pill">{researchEvidence.length || contextEvent?.evidence_count || 0} evidence</span>
              </div>
              <EvidenceSummary contextEvent={contextEvent} finalResult={finalResult} />
            </section>
          </section>

          <section className="split">
            <section className="panel">
              <div className="section-heading">
                <h2>工具调用与风险</h2>
                <span className="pill">{toolResults.length} tools</span>
              </div>
              <div className="tool-result-list">
                {toolResults.length === 0 ? <p className="muted">工具结果会随 completed 事件显示。</p> : null}
                {toolResults.map((item) => (
                  <div className={`tool-result ${item.permission_action || "deny"}`} key={`${item.tool}-${item.status}`}>
                    <strong>{item.tool}</strong>
                    <span>{item.status} · {item.permission_action}</span>
                    <small>{item.permission_reason || item.result?.summary || "无额外说明"}</small>
                  </div>
                ))}
              </div>
            </section>

            <section className="panel">
              <div className="section-heading">
                <h2>最终回答</h2>
                <span className="pill">{finalResult.status || "pending"}</span>
              </div>
              <pre className="answer-box">{finalAnswerEvent?.final_answer || finalResult.final_report || safeJson(output)}</pre>
            </section>
          </section>
        </section>

        <aside className="rightbar">
          <section className="panel compact">
            <h2>权限矩阵</h2>
            <div className="permission-list">
              {activeTools.map(([tool, access]) => (
                <div className={`permission-row ${getToolAction(access)}`} key={tool}>
                  <strong>{tool}</strong>
                  <span>{getToolAction(access)} · {getToolDomain(access)}</span>
                  <small>{getToolReason(access)}</small>
                </div>
              ))}
            </div>
          </section>

          <section className="panel compact">
            <h2>接口快捷诊断</h2>
            <div className="diagnostic-list">
              {DIAGNOSTICS.map((item) => {
                const allowed = isDomainAllowed(item.domain);
                return (
                  <button
                    type="button"
                    className={allowed ? "diagnostic-item" : "diagnostic-item blocked"}
                    key={item.id}
                    disabled={!allowed}
                    onClick={() => runDiagnostic(item)}
                  >
                    <strong>{item.label}</strong>
                    <span>{allowed ? item.domain : "无权限"}</span>
                  </button>
                );
              })}
            </div>
          </section>

          <section className="panel compact">
            <h2>诊断响应</h2>
            <pre className="diagnostic-output">{safeJson(diagnostics)}</pre>
          </section>
        </aside>
      </section>
    </main>
  );
}

function MetricCard({ label, value, note }) {
  return (
    <article className="metric-card">
      <span className="metric-label">{label}</span>
      <strong>{value}</strong>
      <span className="metric-note">{note}</span>
    </article>
  );
}

function TimelineItem({ payload }) {
  return (
    <li className={`timeline-item ${payload.event || "message"}`}>
      <span className="timeline-marker" />
      <div className="timeline-body">
        <div className="timeline-meta">
          #{payload.sequence || "-"} {payload.stage || "workflow"} · {payload.event || "message"}
        </div>
        <div className="timeline-message">{payload.message || payload.summary || ""}</div>
        <details className="timeline-detail">
          <summary>Payload</summary>
          <pre>{safeJson(payload)}</pre>
        </details>
      </div>
    </li>
  );
}

function EvidenceSummary({ contextEvent, finalResult }) {
  const quality = contextEvent?.retrieval_quality || finalResult.retrieval_quality || {};
  const gaps = contextEvent?.gaps || finalResult.gaps || [];
  const conflicts = contextEvent?.conflicts || finalResult.conflicts || [];
  const citations = contextEvent?.citations || [];

  return (
    <div className="evidence-summary">
      <div className="quality-strip">
        <span>status: {quality.status || "pending"}</span>
        <span>research_rounds: {contextEvent?.research_rounds || finalResult.research_rounds || "-"}</span>
        <span>evidence_score: {Number(contextEvent?.evidence_score ?? finalResult.evidence_score ?? 0).toFixed(2)}</span>
      </div>
      <section>
        <h3>citations</h3>
        <div className="tag-list">
          {citations.length === 0 ? <span>等待 context_retrieved</span> : null}
          {citations.map((citation) => (
            <span key={citation}>{citation}</span>
          ))}
        </div>
      </section>
      <section>
        <h3>gaps</h3>
        <ul>
          {gaps.length === 0 ? <li>暂无证据缺口</li> : null}
          {gaps.map((gap) => (
            <li key={gap}>{gap}</li>
          ))}
        </ul>
      </section>
      <section>
        <h3>conflicts</h3>
        <pre>{safeJson(conflicts)}</pre>
      </section>
    </div>
  );
}
