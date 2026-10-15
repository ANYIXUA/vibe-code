import { useEffect, useMemo, useRef, useState } from "react";
import { responseError } from "./apiErrors.js";
import { createCustomerReport, createTaskPresentation } from "./reportAdapter.js";
import { createWebSocketTaskStream } from "./websocketTaskStream.js";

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
  { id: "runtime", label: "运行态状态", method: "GET", path: "/api/v1/code-agent/runtime/status", domain: "runtime" },
  { id: "tools", label: "工具注册表", method: "GET", path: "/api/v1/code-agent/tools", domain: "code_docs" },
  { id: "llm", label: "模型状态", method: "GET", path: "/api/v1/code-agent/llm/status", domain: "runtime" },
  { id: "code_index", label: "代码索引", method: "GET", path: "/api/v1/code-agent/code-index/summary", domain: "code_docs" },
  { id: "api_routes", label: "API 路由", method: "GET", path: "/api/v1/code-agent/code-index/api-routes", domain: "code_docs" },
  { id: "intent", label: "意图预览", method: "POST", path: "/api/v1/code-agent/intent/preview", domain: "code_docs" },
];

const WORK_MODES = [
  {
    id: "agent",
    label: "Agent 模式",
    description: "Planner 规划任务，Executor 执行单步动作并回报观察结果。",
  },
  {
    id: "rag",
    label: "RAG 模式",
    description: "聚焦检索证据、证据质量和回答生成，适合知识问答与文档溯源。",
  },
];

const WORKFLOW_STEPS = [
  { id: "planner", label: "planner", title: "任务规划" },
  { id: "executor", label: "executor", title: "执行核查" },
  { id: "retrieval", label: "retrieval", title: "证据质量" },
  { id: "finalizer", label: "finalizer", title: "生成报告" },
];

function selectedAgentName(agentName) {
  return agentName || "general";
}

function safeJson(value) {
  return JSON.stringify(value || {}, null, 2);
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function getObjectSize(value) {
  return isPlainObject(value) ? Object.keys(value).length : 0;
}

function compactText(value, fallback = "暂无") {
  if (value === null || value === undefined || value === "") {
    return fallback;
  }
  if (typeof value === "boolean") {
    return value ? "已配置" : "未配置";
  }
  return String(value);
}

function firstText(...values) {
  return values.find((value) => typeof value === "string" && value.trim()) || "";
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

function normalizeTaskEvent(eventRecord) {
  const payload = { ...(eventRecord.payload || {}) };
  payload.sequence ??= eventRecord.sequence;
  payload.event ??= eventRecord.event;
  payload.stage ??= eventRecord.stage;
  payload.message ??= eventRecord.message;
  payload.created_at ??= eventRecord.created_at;
  return payload;
}

function eventBelongsToStep(event, stepId) {
  const stage = String(event?.stage || "").toLowerCase();
  const name = String(event?.event || "").toLowerCase();
  if (stage === stepId || stage.includes(stepId)) {
    return true;
  }
  if (stepId === "planner") {
    return name.includes("plan") || name.includes("intent") || name === "task_queued" || name.includes("human_confirm");
  }
  if (stepId === "executor") {
    return name.includes("react") || name.includes("executor") || name.includes("tool") || stage.includes("mcp");
  }
  if (stepId === "retrieval") {
    return name.includes("retriev") || name.includes("context") || name.includes("evidence");
  }
  if (stepId === "finalizer") {
    return name.includes("review") || name.includes("risk") || name.includes("answer") || name.includes("complete") || name.includes("report");
  }
  return false;
}

function stepIdForEvent(event) {
  return WORKFLOW_STEPS.find((step) => eventBelongsToStep(event, step.id))?.id || "workflow";
}

function summarizeStepEvent(event) {
  return firstText(event?.customer_message, event?.public_message, event?.message, event?.summary, event?.event);
}

function buildStepCards(events = [], finalResult = {}) {
  const eventList = Array.isArray(events) ? events : [];
  return WORKFLOW_STEPS.map((step, index) => {
    const matches = eventList.filter((event) => eventBelongsToStep(event, step.id));
    const latest = matches[matches.length - 1];
    const status = latest ? (latest.event === "failed" ? "异常" : "已记录") : index === 0 && !eventList.length ? "等待任务" : "待执行";
    const evidenceCount =
      latest?.evidence_count ||
      latest?.research_evidence?.length ||
      finalResult?.research_evidence?.length ||
      finalResult?.evidence_count ||
      0;
    const detail = latest || {
      stage: step.id,
      status: "pending",
      message: "该步骤还没有收到事件。提交任务后，这里会显示真实执行信息。",
    };
    return {
      ...step,
      status,
      eventCount: matches.length,
      evidenceCount,
      summary: summarizeStepEvent(latest) || "等待该步骤产生真实事件。",
      detail,
    };
  });
}

async function readJsonResponse(response) {
  const text = await response.text();
  if (!text) {
    return {};
  }
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function websocketUrl(path) {
  const url = new URL(path, window.location.href);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return url.toString();
}

function lastPersistedSequence(items) {
  return items.reduce((maximum, item) => Math.max(maximum, Number(item.sequence) || 0), 0);
}

export default function App() {
  const [health, setHealth] = useState({ text: "Checking", state: "" });
  const [auth, setAuth] = useState({ token: "", user: null, state: "signed_out", pill: "未登录" });
  const [credentials, setCredentials] = useState({ username: "", password: "" });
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
  const [workMode, setWorkMode] = useState("agent");
  const [runtimeStatus, setRuntimeStatus] = useState(null);
  const [runtimeState, setRuntimeState] = useState({ text: "未加载", state: "idle" });
  const [highlightedStep, setHighlightedStep] = useState("");
  const [confirmationSubmitting, setConfirmationSubmitting] = useState(false);
  const [confirmationOutcome, setConfirmationOutcome] = useState("");
  const activeStream = useRef(null);
  const highlightTimer = useRef(null);
  const confirmationInFlight = useRef(false);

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
  const taskPresentation = useMemo(
    () => createTaskPresentation({ events, task: activeTask }),
    [activeTask, events],
  );
  const pendingConfirmation = taskPresentation.pendingConfirmation;
  const stepCards = useMemo(
    () => buildStepCards(taskPresentation.timeline, finalResult),
    [finalResult, taskPresentation.timeline],
  );
  const customerReport = useMemo(
    () =>
      createCustomerReport({
        events,
        output,
        finalResult,
        finalAnswer: finalAnswerEvent?.final_answer,
        contextEvent,
      }),
    [contextEvent, events, finalAnswerEvent, finalResult, output],
  );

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
    const body = await readJsonResponse(response);
    if (!response.ok) {
      throw responseError(body, response.status);
    }
    return body || {};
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
      await loadServerTasks(body.access_token).catch(() => null);
      await refreshRuntimeStatus(body.access_token);
      setOutput({ user, agents: profileResponse.agents, role: profileResponse.role });
    } catch (error) {
      setAuth((current) => ({ ...current, state: "error", pill: "登录失败" }));
      setOutput({ error: String(error.message || error) });
    }
  }

  function handleLogout() {
    cancelActiveStream();
    setAuth({ token: "", user: null, state: "signed_out", pill: "未登录" });
    setRoleSummary(null);
    setAgents(FALLBACK_AGENTS);
    setAgentName("general");
    setEvents([]);
    setOutput({});
    setActiveTask(null);
    setRecentTasks([]);
    setStreamState({ text: "Idle", state: "idle" });
    setDiagnostics({});
    setRuntimeStatus(null);
    setRuntimeState({ text: "未加载", state: "idle" });
    setHighlightedStep("");
    setWorkMode("agent");
    localStorage.removeItem(RECENT_TASKS_KEY);
  }

  function resetTaskComposer() {
    cancelActiveStream();
    setQuery(DEFAULT_QUERY);
    setEvents([]);
    setOutput({});
    setActiveTask(null);
    setStreamState({ text: "Idle", state: "idle" });
    setHighlightedStep("");
    setConfirmationOutcome("");
    setConfirmationSubmitting(false);
  }

  function saveRecentTask(task) {
    setRecentTasks((current) => {
      const next = [task, ...current.filter((item) => item.task_id !== task.task_id)].slice(0, 8);
      localStorage.setItem(RECENT_TASKS_KEY, JSON.stringify(next));
      return next;
    });
  }

  async function loadServerTasks(tokenOverride = auth.token) {
    if (!tokenOverride) {
      return null;
    }
    const body = await request("/api/v1/code-agent/tasks?limit=8", { method: "GET" }, tokenOverride);
    const tasks = body.tasks || [];
    setRecentTasks(tasks);
    localStorage.setItem(RECENT_TASKS_KEY, JSON.stringify(tasks));
    return body;
  }

  async function refreshRuntimeStatus(tokenOverride = auth.token) {
    if (!tokenOverride) {
      setRuntimeState({ text: "未登录", state: "error" });
      return null;
    }
    try {
      setRuntimeState({ text: "Checking", state: "running" });
      const body = await request("/api/v1/code-agent/runtime/status", { method: "GET" }, tokenOverride);
      setRuntimeStatus(body);
      setRuntimeState({ text: "Live", state: "ok" });
      return body;
    } catch (error) {
      setRuntimeState({ text: "无权限", state: "error" });
      setRuntimeStatus({ error: String(error.message || error) });
      return null;
    }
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
      setConfirmationOutcome("");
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
      loadServerTasks(auth.token).catch(() => {});
      refreshRuntimeStatus(auth.token).catch(() => {});
      if (task.task_id) {
        autoStartTaskStream(task.task_id, auth.token);
      }
    } catch (error) {
      setOutput({ error: String(error.message || error) });
      setStreamState({ text: "Rejected", state: "error" });
    }
  }

  function autoStartTaskStream(taskId, token, afterSequence = 0) {
    cancelActiveStream();
    setStreamState({ text: "Connecting", state: "running" });
    streamTaskEvents(taskId, token || auth.token, afterSequence);
  }

  async function restoreTaskFromServer(taskId) {
    if (!auth.token) {
      setOutput({ error: "请先登录，再回放任务事件。" });
      return;
    }
    try {
      cancelActiveStream();
      setStreamState({ text: "Restoring", state: "running" });
      const snapshot = await request(`/api/v1/code-agent/tasks/${taskId}`, { method: "GET" });
      const eventResponse = await request(`/api/v1/code-agent/tasks/${taskId}/events`, { method: "GET" });
      const restoredEvents = (eventResponse.events || []).map(normalizeTaskEvent);
      const task = snapshot.task || {};
      setActiveTask(task);
      setEvents(restoredEvents);
      setOutput(snapshot);
      setConfirmationOutcome("");
      const lastSequence = lastPersistedSequence(restoredEvents);
      // The REST response is one page; replay the rest even for paused or finished tasks.
      autoStartTaskStream(taskId, auth.token, lastSequence);
    } catch (error) {
      setStreamState({ text: "Restore failed", state: "error" });
      setOutput({ error: String(error.message || error) });
    }
  }

  function streamTaskEvents(taskId, token, afterSequence = 0) {
    let stream;
    stream = createWebSocketTaskStream({
      taskId,
      token,
      afterSequence,
      buildUrl: websocketUrl,
      onReady: () => setStreamState({ text: "Streaming", state: "running" }),
      onTaskEvent: handleWebSocketTaskEvent,
      onTaskState: ({ status, streamState: nextState }) => {
        setActiveTask((current) => ({ ...(current || {}), status }));
        setStreamState(nextState);
        updateRecentTaskStatus(status);
      },
      onReconnect: ({ attempt, afterSequence: resumeSequence }) => {
        setStreamState({ text: `Reconnecting (${attempt})`, state: "running" });
        appendEvent({
          event: "connection_retry",
          stage: "websocket",
          message: `连接中断，正在从事件序号 ${resumeSequence} 继续。`,
        });
      },
      onError: (error) => handleStreamError(error, stream),
      onEnd: (message) => {
        if (message.type === "stream_paused") setConfirmationOutcome("");
        finishActiveStream(stream);
      },
    });
    activeStream.current = stream;
    return stream;
  }

  function handleWebSocketTaskEvent(payload) {
    appendEvent(payload);
    if (payload.event === "answer_generated") {
      setOutput({ final_answer: payload.final_answer });
    }
    if (["human_confirm_required", "waiting_confirmation"].includes(payload.event) && !payload.task_status) {
      setActiveTask((current) => ({ ...(current || {}), status: "waiting_confirmation" }));
      setStreamState({ text: "等待确认", state: "waiting" });
      updateRecentTaskStatus("waiting_confirmation");
      return "pause";
    }
    if (payload.event === "completed") {
      setOutput(payload.result || payload);
      setStreamState({ text: "Completed", state: "ok" });
      updateRecentTaskStatus(payload.result?.status || "completed");
      refreshRuntimeStatus(auth.token).catch(() => {});
      return "terminal";
    }
    if (payload.event === "failed" && (!payload.task_status || payload.task_status === "failed")) {
      setOutput(payload);
      setStreamState({ text: "Failed", state: "error" });
      updateRecentTaskStatus("failed");
      refreshRuntimeStatus(auth.token).catch(() => {});
      return "terminal";
    }
    return "continue";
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

  function handleStreamError(error, stream = activeStream.current) {
    if (activeStream.current !== stream) {
      return;
    }
    appendEvent({
      event: "connection_error",
      stage: "websocket",
      message: String(error.message || error || "WebSocket connection failed."),
    });
    setStreamState({ text: "Interrupted", state: "error" });
    finishActiveStream(stream);
  }

  function cancelActiveStream() {
    if (activeStream.current) {
      const socket = activeStream.current;
      activeStream.current = null;
      socket.cancel("client_cancelled");
    }
  }

  function finishActiveStream(stream = activeStream.current) {
    if (activeStream.current === stream) {
      activeStream.current = null;
    }
  }

  function appendEvent(payload) {
    setEvents((current) => {
      const sequence = Number(payload.sequence) || 0;
      if (sequence > 0 && current.some((item) => Number(item.sequence) === sequence)) {
        return current;
      }
      return [...current, payload];
    });
  }

  async function handleConfirmation(decision) {
    if (
      !pendingConfirmation ||
      !activeTask?.task_id ||
      streamState.state !== "waiting" ||
      confirmationSubmitting ||
      confirmationInFlight.current ||
      confirmationOutcome
    ) {
      return;
    }
    confirmationInFlight.current = true;
    setConfirmationSubmitting(true);
    try {
      const body = await request(`/api/v1/code-agent/tasks/${activeTask.task_id}/confirm`, {
        method: "POST",
        body: JSON.stringify({
          tool_call_id: pendingConfirmation.toolCallId,
          decision,
          confirmation_token: pendingConfirmation.confirmationToken,
        }),
      });
      setConfirmationOutcome(decision);
      setActiveTask((current) => ({ ...(current || {}), status: body.task_status || "queued" }));
      appendEvent({
        event: "confirmation_submitted",
        stage: "confirmation",
        message: decision === "approve" ? "已批准执行，任务正在恢复。" : "已拒绝操作，任务正在安全收尾。",
        tool_call_id: pendingConfirmation.toolCallId,
      });
      setStreamState({ text: "恢复执行", state: "running" });
      autoStartTaskStream(activeTask.task_id, auth.token, lastPersistedSequence(events));
    } catch (error) {
      setOutput({ error: "确认操作未提交。该请求可能已处理或已经过期，请刷新任务状态。" });
      setStreamState({ text: "确认失败", state: "error" });
    } finally {
      confirmationInFlight.current = false;
      setConfirmationSubmitting(false);
    }
  }

  function revealStepEvents(stepId) {
    if (!stepId) {
      return;
    }
    window.clearTimeout(highlightTimer.current);
    setHighlightedStep(stepId);
    requestAnimationFrame(() => {
      const target = document.querySelector(`.timeline-item[data-step-id="${stepId}"]`);
      target?.scrollIntoView({ behavior: "smooth", block: "center" });
    });
    highlightTimer.current = window.setTimeout(() => {
      setHighlightedStep((current) => (current === stepId ? "" : current));
    }, 2200);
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
      if (item.id === "runtime") {
        setRuntimeStatus(result);
        setRuntimeState({ text: "Live", state: "ok" });
      }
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

  if (auth.state !== "signed_in") {
    return (
      <LoginScreen
        credentials={credentials}
        auth={auth}
        health={health}
        output={output}
        onChangeCredentials={setCredentials}
        onSubmit={handleLogin}
        onRefreshHealth={checkHealth}
      />
    );
  }

  return (
    <main className="product-shell agent-console-shell">
      <header className="console-topbar">
        <div className="console-brand-lockup">
          <span aria-hidden="true">CA</span>
          <div>
            <strong>CodeAgent</strong>
            <h1>CodeAgent 研发排障工作台</h1>
            <small>Enterprise Console</small>
          </div>
          <em>v2.0-workbench</em>
        </div>
        <div className="topbar-actions">
          <a className="progress-link" href="/console/progress.html">
            项目进展
          </a>
          <span className={`status ${health.state}`}>{health.text}</span>
          <button type="button" className="icon-button" title="刷新健康状态" onClick={checkHealth}>
            ↻
          </button>
          <UserCluster auth={auth} roleSummary={roleSummary} onLogout={handleLogout} />
        </div>
      </header>

      <section className="agent-console-grid">
        <aside className="product-sidebar session-sidebar" aria-label="会话控制">
          <button type="button" className="primary-action" onClick={resetTaskComposer}>
            + 新建任务
          </button>

          <section className="sidebar-section">
            <div className="section-heading">
              <h2>历史任务</h2>
              <button type="button" className="text-button" onClick={() => loadServerTasks(auth.token)}>
                刷新
              </button>
            </div>
            <div className="recent-list">
              {recentTasks.length === 0 ? <p className="muted">提交任务后会从后端恢复最近 8 条记录。</p> : null}
              {recentTasks.map((task) => (
                <button type="button" className="recent-item" key={task.task_id} onClick={() => restoreTaskFromServer(task.task_id)}>
                  <strong>{task.query}</strong>
                  <span>{task.agent} · {task.status || "queued"}</span>
                </button>
              ))}
            </div>
          </section>

          <section className="sidebar-section" id="new-task">
            <h2>模式选择</h2>
            <WorkModeTabs workMode={workMode} onChange={setWorkMode} />
          </section>

          <section className="sidebar-section">
            <h2>{workMode === "agent" ? "Agent 模式配置" : "RAG 模式配置"}</h2>
            <label htmlFor="agent-select">Agent Profile</label>
            <select id="agent-select" value={agentName} onChange={(event) => setAgentName(event.target.value)}>
              {agents.map((agent) => (
                <option value={agent.name} key={agent.name}>
                  {agent.name}
                </option>
              ))}
            </select>
            <p className="muted">
              {workMode === "agent"
                ? activeAgent.description || "完整 CodeAgent 链路会展示每一步执行信息。"
                : "RAG 模式聚焦检索、证据聚合和回答生成，提交仍复用当前任务通道。"}
            </p>
          </section>

          <section className="sidebar-section runtime-panel">
            <h2>本次会话</h2>
            <div className="session-metrics">
              <MetricCard label="Task" value={activeTask?.task_id || "-"} note={activeTask?.status || "尚未提交"} />
              <MetricCard label="Events" value={events.length} note={streamState.text} />
            </div>
            <div className="task-status-strip">
              <span>模式: {workMode === "agent" ? "Agent" : "RAG"}</span>
              <span>角色: {roleSummary?.name || auth.user?.role || "pending"}</span>
            </div>
          </section>
        </aside>

        <section className="product-content console-mainstream">
          <section className="conversation-panel anchor-panel" id="task-stream">
            <div className="message-row user-message">
              <div className="avatar">U</div>
              <div>
                <span className="message-author">用户</span>
                <div className="message-bubble">{query || "请输入要排查的工程问题。"}</div>
              </div>
            </div>

            <div className="message-row agent-message">
              <div className="avatar agent-avatar">CA</div>
              <div className="agent-response">
                <div className="section-heading">
                  <div>
                    <span className="message-author">CodeAgent</span>
                    <p className="muted">
                      {activeTask?.task_id ? `Task ${activeTask.task_id}` : "提交任务后自动连接真实事件流。"}
                    </p>
                  </div>
                  <span className={`stream-state ${streamState.state}`}>{streamState.text}</span>
                </div>
                <div className="execution-strip" aria-live="polite">
                  {stepCards.slice(0, workMode === "rag" ? 3 : stepCards.length).map((step) => (
                    <span className={step.eventCount ? "active" : ""} key={step.id}>
                      {step.label}: {step.status}
                    </span>
                  ))}
                </div>
                {taskPresentation.contextTrust?.isSensitive ? (
                  <div className="context-trust-badge" role="status">
                    <strong>{taskPresentation.contextTrust.label}</strong>
                    <span>{taskPresentation.contextTrust.boundaryToolName || "受控工具结果"}</span>
                  </div>
                ) : null}
                <ExecutionStateRail activeState={taskPresentation.state} />
                {pendingConfirmation && streamState.state === "waiting" && !confirmationOutcome ? (
                  <ConfirmationCard
                    pending={pendingConfirmation.card}
                    confirmationSubmitting={confirmationSubmitting}
                    onApprove={() => handleConfirmation("approve")}
                    onReject={() => handleConfirmation("reject")}
                  />
                ) : null}
                <ol className="timeline">
                  {taskPresentation.timeline.length === 0 ? (
                    <li className="timeline-empty">还没有事件。提交任务后，这里会实时显示 planner、executor 和 retrieval 等步骤。</li>
                  ) : null}
                  {taskPresentation.timeline.map((item, index) => {
                    const stepId = stepIdForEvent(item);
                    return (
                      <TimelineItem
                        payload={item}
                        stepId={stepId}
                        highlighted={highlightedStep === stepId}
                        key={eventKey(item, index)}
                      />
                    );
                  })}
                </ol>
              </div>
            </div>
          </section>

          <section className="customer-report-panel" id="customer-report">
            <div className="section-heading">
              <h2>客户可读报告</h2>
              <span className="pill">{finalResult.status || "pending"}</span>
            </div>
            <CustomerResultPanel report={customerReport} output={output} finalResult={finalResult} />
          </section>

          <form className="composer-bar" onSubmit={queueTask}>
            <label className="sr-only" htmlFor="query">
              工程问题
            </label>
            <div className="composer-control">
              <textarea
                id="query"
                rows="2"
                value={query}
                placeholder={workMode === "agent" ? "描述工程问题、接口报错或上线风险..." : "输入要检索的知识问题或文档线索..."}
                onChange={(event) => setQuery(event.target.value)}
              />
              <div className="composer-tags" aria-label="当前提交设置">
                <span>{workMode === "agent" ? "Agent 全链路" : "RAG 检索问答"}</span>
                <span>{selectedAgentName(agentName)}</span>
              </div>
              <button
                type="submit"
                className="composer-submit-button"
                aria-label="提交并追踪"
                title="提交并追踪"
                disabled={!auth.token || health.state === "error"}
              >
                <span aria-hidden="true">→</span>
              </button>
            </div>
          </form>
        </section>

        <aside className="rightbar step-inspector" aria-label="步骤执行信息">
          <StepInspectorPanel stepCards={stepCards} workMode={workMode} highlightedStep={highlightedStep} onRevealStep={revealStepEvents} />
        </aside>
      </section>
    </main>
  );
}

function ExecutionStateRail({ activeState }) {
  const states = [
    ["analyzing", "分析"],
    ["calling_tool", "工具"],
    ["waiting_confirmation", "确认"],
    ["modifying", "修改"],
    ["verifying", "验证"],
    ["completed", "完成"],
  ];
  const activeIndex = Math.max(0, states.findIndex(([key]) => key === activeState?.key));
  return (
    <div className={`execution-state-rail ${activeState?.tone || "running"}`} aria-label={`当前状态：${activeState?.label || "正在分析"}`}>
      <strong>{activeState?.label || "正在分析"}</strong>
      <div>
        {states.map(([key, label], index) => (
          <span className={index <= activeIndex ? "reached" : ""} data-state={key} key={key}>
            {label}
          </span>
        ))}
      </div>
    </div>
  );
}

function ConfirmationCard({ pending, confirmationSubmitting, onApprove, onReject }) {
  const argumentsList = Object.entries(pending.arguments || {});
  return (
    <section className="confirmation-permit" aria-labelledby="confirmation-title">
      <div className="confirmation-permit-header">
        <div>
          <span>Execution permit · {pending.riskTier}</span>
          <h3 id="confirmation-title">需要你确认这次操作</h3>
        </div>
        <strong>{pending.toolName}</strong>
      </div>
      <p>{pending.reason}</p>
      <dl>
        {argumentsList.length ? argumentsList.map(([key, value]) => (
          <div key={key}>
            <dt>{key}</dt>
            <dd>{value}</dd>
          </div>
        )) : (
          <div>
            <dt>参数</dt>
            <dd>参数已由安全网关校验并脱敏。</dd>
          </div>
        )}
        <div>
          <dt>有效期</dt>
          <dd>{pending.expiresAt ? new Date(pending.expiresAt).toLocaleString("zh-CN") : "短时有效"}</dd>
        </div>
        {pending.budgetUsage ? (
          <div>
            <dt>预算</dt>
            <dd>
              {pending.budgetUsage.bucketName}: {pending.budgetUsage.used} + {pending.budgetUsage.requested} / {pending.budgetUsage.limit} {pending.budgetUsage.unit}
            </dd>
          </div>
        ) : null}
      </dl>
      <div className="confirmation-actions">
        <button type="button" className="reject-action" onClick={onReject} disabled={confirmationSubmitting}>
          拒绝操作
        </button>
        <button type="button" className="approve-action" onClick={onApprove} disabled={confirmationSubmitting}>
          {confirmationSubmitting ? "正在提交" : "批准执行"}
        </button>
      </div>
    </section>
  );
}

function WorkModeTabs({ workMode, onChange }) {
  return (
    <div className="work-mode-tabs" role="tablist" aria-label="选择工作模式">
      {WORK_MODES.map((mode) => (
        <button
          type="button"
          role="tab"
          id={`work-mode-${mode.id}`}
          aria-selected={workMode === mode.id}
          aria-controls={`work-mode-panel-${mode.id}`}
          className={workMode === mode.id ? "active" : ""}
          key={mode.id}
          onClick={() => onChange(mode.id)}
        >
          <span>{mode.label}</span>
          <small>{mode.description}</small>
        </button>
      ))}
    </div>
  );
}

function StepInspectorPanel({ stepCards, workMode, highlightedStep, onRevealStep }) {
  const visibleSteps = workMode === "rag" ? stepCards.filter((step) => ["retrieval", "finalizer"].includes(step.id)) : stepCards;
  return (
    <div className="step-inspector-panel">
      <div className="step-inspector-header">
        <div>
          <p className="eyebrow">Execution Trace</p>
          <h2>步骤执行信息</h2>
        </div>
        <span className="pill">{workMode === "agent" ? "Agent" : "RAG"}</span>
      </div>
      <div className="step-card-list">
        {visibleSteps.map((step, index) => (
          <article
            className={`step-card ${step.eventCount ? "has-event" : "pending"}`}
            data-step-id={step.id}
            data-highlighted={highlightedStep === step.id ? "true" : "false"}
            key={step.id}
          >
            <div className="step-card-number">{String(index + 1).padStart(2, "0")}</div>
            <div className="step-card-header">
              <div>
                <span>{step.label}</span>
                <h3>{step.title}</h3>
              </div>
              <span className="step-status-muted">{step.eventCount ? "已记录" : "待执行"}</span>
            </div>
            <p>{step.summary}</p>
            <details className="step-detail" onToggle={(event) => event.currentTarget.open && onRevealStep?.(step.id)}>
              <summary>
                <span>查看完整信息</span>
              </summary>
              <pre>{safeJson(step.detail)}</pre>
            </details>
          </article>
        ))}
      </div>
    </div>
  );
}

function CustomerFormalReport({ report }) {
  const sections = report?.customerView?.sections || [];
  return (
      <div className="customer-formal-report">
      {sections.map((section) => {
        const sectionClass = [
          "formal-report-section",
          section.id === "result" ? "result-section final-answer-card" : "process-section",
        ]
          .filter(Boolean)
          .join(" ");
        return (
          <article className={sectionClass} key={section.id}>
            <span>{section.kind}</span>
            <h3>{section.title}</h3>
            <FormattedReport text={section.text} />
          </article>
        );
      })}
    </div>
  );
}

function CustomerResultPanel({ report, output, finalResult }) {
  const errorText = output?.error || finalResult?.error || "";
  const hasOutput = getObjectSize(output) > 0;

  return (
    <div className="customer-result">
      {errorText ? (
        <div className="result-alert danger">
          <strong>处理失败</strong>
          <p>{errorText}</p>
        </div>
      ) : null}

      {hasOutput || report ? (
        <CustomerFormalReport report={report} />
      ) : (
        <CustomerEmptyResult hasOutput={hasOutput} user={output?.user} agents={output?.agents} />
      )}
    </div>
  );
}

function CustomerEmptyResult({ hasOutput, user, agents }) {
  if (user) {
    return (
      <div className="result-empty ready">
        <strong>工作台已准备好</strong>
        <p>
          已为 {user.username || "当前用户"} 加载 {agents?.length || 0} 个 Agent Profile。提交任务后，这里会显示客户可读报告、证据摘要和风险提示。
        </p>
      </div>
    );
  }
  return (
    <div className="result-empty">
      <strong>{hasOutput ? "等待报告生成" : "还没有任务结果"}</strong>
      <p>提交问题后，系统会把事件流、检索证据和最终回答整理成演示友好的报告。</p>
    </div>
  );
}

function FormattedReport({ text }) {
  const lines = String(text || "")
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);

  if (!lines.length) {
    return null;
  }

  return (
    <article className="formatted-report">
      {lines.map((line, index) => {
        if (line.startsWith("### ")) {
          return <h4 key={`${line}-${index}`}>{line.replace(/^###\s+/, "")}</h4>;
        }
        if (line.startsWith("## ")) {
          return <h3 key={`${line}-${index}`}>{line.replace(/^##\s+/, "")}</h3>;
        }
        if (/^[-*]\s+/.test(line)) {
          return (
            <p className="report-bullet" key={`${line}-${index}`}>
              {line.replace(/^[-*]\s+/, "")}
            </p>
          );
        }
        return <p key={`${line}-${index}`}>{line}</p>;
      })}
    </article>
  );
}

function DiagnosticSummaryPanel({ diagnostics }) {
  const entries = Object.entries(diagnostics || {});
  return (
    <div className="diagnostic-summary">
      {entries.length === 0 ? (
        <div className="diagnostic-empty">
          <strong>还没有诊断结果</strong>
          <p>点击上方快捷诊断后，这里会显示运行状态、模型状态或工具清单摘要。</p>
        </div>
      ) : (
        entries.map(([id, result]) => <DiagnosticCard id={id} result={result} key={id} />)
      )}
      <TechnicalDetails title="查看技术详情" data={diagnostics} />
    </div>
  );
}

function DiagnosticCard({ id, result }) {
  const summary = summarizeDiagnostic(id, result);
  return (
    <article className={`diagnostic-card ${summary.tone}`}>
      <div className="diagnostic-card-header">
        <strong>{summary.title}</strong>
        <span>{summary.status}</span>
      </div>
      <div className="diagnostic-fields">
        {summary.fields.map((field) => (
          <div key={field.label}>
            <span>{field.label}</span>
            <strong>{field.value}</strong>
          </div>
        ))}
      </div>
    </article>
  );
}

function summarizeDiagnostic(id, result) {
  const value = result || {};
  const titleMap = {
    runtime: "运行态状态",
    tools: "工具注册表",
    llm: "模型状态",
    code_index: "代码索引",
    api_routes: "API 路由",
    intent: "意图预览",
  };

  if (value.error) {
    return {
      title: titleMap[id] || id,
      status: "异常",
      tone: "danger",
      fields: [{ label: "原因", value: compactText(value.error) }],
    };
  }

  if (id === "llm" || value.llm) {
    const llm = value.llm || value;
    return {
      title: "模型状态",
      status: llm.api_key_configured ? "可调用" : "缺少密钥",
      tone: llm.api_key_configured ? "ok" : "warning",
      fields: [
        { label: "服务商", value: compactText(llm.provider) },
        { label: "模型", value: compactText(llm.model || llm.chat_model) },
        { label: "API Key", value: compactText(Boolean(llm.api_key_configured)) },
      ],
    };
  }

  if (id === "runtime" || value.queue) {
    const queue = value.queue || {};
    return {
      title: "运行态状态",
      status: "正常",
      tone: "ok",
      fields: [
        { label: "事件流", value: compactText(queue.stream_length, "0") },
        { label: "待处理", value: compactText(queue.pending, "0") },
        { label: "DLQ", value: compactText(queue.dlq_length, "0") },
      ],
    };
  }

  if (id === "tools" || value.tools) {
    const count = Array.isArray(value.tools) ? value.tools.length : getObjectSize(value.tools);
    return {
      title: "工具注册表",
      status: "已加载",
      tone: "ok",
      fields: [
        { label: "可见工具", value: compactText(count, "0") },
        { label: "请求人", value: compactText(value.requested_by) },
      ],
    };
  }

  const fields = Object.entries(value)
    .filter(([, item]) => ["string", "number", "boolean"].includes(typeof item))
    .slice(0, 3)
    .map(([key, item]) => ({ label: key, value: compactText(item) }));

  return {
    title: titleMap[id] || id,
    status: "已返回",
    tone: "ok",
    fields: fields.length ? fields : [{ label: "字段数", value: getObjectSize(value) }],
  };
}

function TechnicalDetails({ title, data }) {
  if (getObjectSize(data) === 0) {
    return null;
  }
  return (
    <details className="technical-details">
      <summary>{title}</summary>
      <pre className="technical-json">{safeJson(data)}</pre>
    </details>
  );
}

function LoginScreen({ credentials, auth, health, output, onChangeCredentials, onSubmit, onRefreshHealth }) {
  const signingIn = auth.state === "signing_in";
  const loginError = auth.state === "error" ? output.error || "登录失败，请检查账号密码或后端状态。" : "";

  return (
    <main className="login-shell">
      <section className="login-brand-panel">
        <div className="login-brand">
          <span>CA</span>
          <strong>CodeAgent</strong>
        </div>
        <div className="login-copy">
          <p className="eyebrow">CodeAgent Workbench</p>
          <h1>登录研发排障工作台</h1>
          <p>进入后再提交真实 CodeAgent 任务、追踪 WebSocket 事件，并按 RBAC 角色加载可用工具。</p>
        </div>
        <div className="login-proof-strip" aria-label="控制台能力边界">
          <span>RBAC</span>
          <span>WebSocket</span>
          <span>Task Queue</span>
          <span>DeepResearch 证据</span>
        </div>
      </section>

      <section className="login-card" aria-labelledby="login-title">
        <div className="section-heading">
          <div>
            <p className="eyebrow">Secure Entry</p>
            <h2 id="login-title">账号登录</h2>
          </div>
          <span className={`status ${health.state}`}>{health.text}</span>
        </div>

        <form className="login-form" onSubmit={onSubmit}>
          <label htmlFor="username">用户名</label>
          <input
            id="username"
            value={credentials.username}
            autoComplete="username"
            onChange={(event) => onChangeCredentials({ ...credentials, username: event.target.value })}
          />

          <label htmlFor="password">密码</label>
          <input
            id="password"
            type="password"
            value={credentials.password}
            autoComplete="current-password"
            onChange={(event) => onChangeCredentials({ ...credentials, password: event.target.value })}
          />

          <button type="submit" disabled={signingIn}>
            {signingIn ? "登录中" : "登录并加载权限"}
          </button>
        </form>

        {loginError ? <div className="login-error">{loginError}</div> : null}

        <div className="login-status-row">
          <span className={`pill ${auth.state === "error" ? "danger" : ""}`}>{auth.pill}</span>
          <button type="button" className="text-button" onClick={onRefreshHealth}>
            刷新服务状态
          </button>
        </div>
      </section>
    </main>
  );
}

function UserCluster({ auth, roleSummary, onLogout }) {
  return (
    <div className="user-cluster">
      <div>
        <strong>{auth.user?.username || "已登录"}</strong>
        <span>{roleSummary?.name || auth.user?.role || "role pending"}</span>
      </div>
      <button type="button" className="text-button" onClick={onLogout}>
        退出
      </button>
    </div>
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

function TimelineItem({ payload, stepId, highlighted }) {
  return (
    <li className={`timeline-item ${payload.event || "message"} ${highlighted ? "highlighted" : ""}`} data-step-id={stepId}>
      <span className="timeline-marker" />
      <div className="timeline-body">
        <div className="timeline-meta">
          #{payload.sequence || "-"} {payload.stage || "workflow"} · {payload.event || "message"}
        </div>
        <div className="timeline-message">{payload.message || "任务状态已更新。"}</div>
        {payload.toolName ? <span className="timeline-tool">{payload.toolName}</span> : null}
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
