import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { CallStatusDot, ConversationCallCards, ResponsePreview, callTone, isCallFinished, isCallRunning, latestRunningCall } from "./CallCards.jsx";
import MarkdownAnswer from "./MarkdownAnswer.jsx";
import { responseError } from "./apiErrors.js";
import {
  createCustomerReport,
  createTaskPresentation,
  formatCustomerReportDownload,
} from "./reportAdapter.js";
import { createWebSocketTaskStream } from "./websocketTaskStream.js";
import { createResponsePreviewState, reduceResponsePreview, isNearConversationBottom } from "./responsePreview.js";
import { useExecutionPanel } from "./useExecutionPanel.js";

const GUEST_TOKEN_KEY = "codeagent.guestToken";
const SESSION_EXPIRED_MESSAGE = "当前登录已失效，请重新登录。";
const FINISHED_TASK_STATUSES = new Set(["completed", "failed", "cancelled"]);

function readGuestToken() {
  try {
    return sessionStorage.getItem(GUEST_TOKEN_KEY);
  } catch {
    return null;
  }
}

function rememberGuestToken(token) {
  try {
    if (token) sessionStorage.setItem(GUEST_TOKEN_KEY, token);
    else sessionStorage.removeItem(GUEST_TOKEN_KEY);
  } catch {
    // 存储受限时仍可在当前页面继续对话。
  }
}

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

// 未选择 Agent 时回退到通用配置。
function selectedAgentName(agentName) {
  return agentName || "general";
}

// 将数据格式化为技术详情中易读的 JSON 文本。
function safeJson(value) {
  return JSON.stringify(value || {}, null, 2);
}

// 判断值是否为非空的非数组对象。
function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

// 统计非数组对象的字段数量。
function getObjectSize(value) {
  return isPlainObject(value) ? Object.keys(value).length : 0;
}

// 为缺失值和布尔值提供适合界面展示的简短文本。
function compactText(value, fallback = "暂无") {
  if (value === null || value === undefined || value === "") {
    return fallback;
  }
  if (typeof value === "boolean") {
    return value ? "已配置" : "未配置";
  }
  return String(value);
}

// 按优先级返回第一个非空文本。
function firstText(...values) {
  return values.find((value) => typeof value === "string" && value.trim()) || "";
}

// 兼容简写和对象形式的工具权限，未配置时默认拒绝。
function getToolAction(access) {
  if (!access) {
    return "deny";
  }
  if (typeof access === "string") {
    return access;
  }
  return access.action || "deny";
}

// 从工具权限配置中读取能力域。
function getToolDomain(access) {
  if (!access || typeof access === "string") {
    return "unknown";
  }
  return access.domain || "unknown";
}

// 从工具权限配置中提取策略原因。
function getToolReason(access) {
  if (!access || typeof access === "string") {
    return "";
  }
  return access.reason || "";
}

// 结合事件类型、序号和位置生成列表项标识。
function eventKey(item, index) {
  return `${item.event || "event"}-${item.sequence || index}-${index}`;
}

// 从事件历史中查找指定类型的最新记录。
function lastMatchingEvent(events, eventName) {
  return [...events].reverse().find((item) => item.event === eventName) || null;
}

// 将持久化事件外层字段补入负载，统一历史与实时事件结构。
function normalizeTaskEvent(eventRecord) {
  const payload = { ...(eventRecord.payload || {}) };
  payload.sequence ??= eventRecord.sequence;
  payload.event ??= eventRecord.event;
  payload.stage ??= eventRecord.stage;
  payload.message ??= eventRecord.message;
  payload.created_at ??= eventRecord.created_at;
  return payload;
}

// 读取接口响应，区分空响应和无法解析的 JSON。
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

// 根据当前页面协议生成同源 WebSocket 地址。
function websocketUrl(path) {
  const url = new URL(path, window.location.href);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return url.toString();
}

// 查找事件列表中的最大序号，作为历史续传位置。
function lastPersistedSequence(items) {
  return items.reduce((maximum, item) => Math.max(maximum, Number(item.sequence) || 0), 0);
}

// 组织登录、任务提交、事件追踪与报告展示的控制台状态。
export default function App() {
  const [health, setHealth] = useState({ text: "Checking", state: "" });
  const [auth, setAuth] = useState({ token: "", user: null, state: "guest_connecting", pill: "正在连接" });
  const [showLogin, setShowLogin] = useState(false);
  const [guestEnabled, setGuestEnabled] = useState(true);
  const [credentials, setCredentials] = useState({ username: "", password: "" });
  const [roleSummary, setRoleSummary] = useState(null);
  const [agents, setAgents] = useState(FALLBACK_AGENTS);
  const [agentName, setAgentName] = useState("general");
  const [query, setQuery] = useState("");
  const [events, setEvents] = useState([]);
  const [responsePreviewState, setResponsePreviewState] = useState(() => createResponsePreviewState());
  const [followingLatest, setFollowingLatest] = useState(true);
  const [output, setOutput] = useState({});
  const [activeTask, setActiveTask] = useState(null);
  const [previousTurns, setPreviousTurns] = useState([]);
  const [composerError, setComposerError] = useState("");
  const [composerBusy, setComposerBusy] = useState(false);
  const [mobileHistoryOpen, setMobileHistoryOpen] = useState(false);
  const [attachmentDraft, setAttachmentDraft] = useState(undefined);
  const [loginRequiredFor, setLoginRequiredFor] = useState(null);
  const [webSearch, setWebSearch] = useState(false);
  const [uploadingAttachment, setUploadingAttachment] = useState(false);
  const [recentTasks, setRecentTasks] = useState([]);
  const [streamState, setStreamState] = useState({ text: "Idle", state: "idle" });
  const [diagnostics, setDiagnostics] = useState({});
  const [runtimeStatus, setRuntimeStatus] = useState(null);
  const [runtimeState, setRuntimeState] = useState({ text: "未加载", state: "idle" });
  const [highlightedStep, setHighlightedStep] = useState("");
  const [confirmationSubmitting, setConfirmationSubmitting] = useState(false);
  const [confirmationOutcome, setConfirmationOutcome] = useState("");
  const queryInput = useRef(null);
  const consoleShell = useRef(null);
  const attachmentInput = useRef(null);
  const conversationMessages = useRef(null);
  const lastRunningCall = useRef(null);
  const previewStateRef = useRef(responsePreviewState);
  const followLatestRef = useRef(true);
  const activeStream = useRef(null);
  const guestConnecting = useRef(false);
  const historyRequest = useRef(null);
  const composerOperation = useRef(null);
  const highlightTimer = useRef(null);
  const confirmationInFlight = useRef(null);
  const executionPanel = useExecutionPanel();

  const activeAgent = useMemo(
    () => agents.find((agent) => agent.name === selectedAgentName(agentName)) || agents[0] || FALLBACK_AGENTS[0],
    [agents, agentName],
  );

  const activeTools = useMemo(() => Object.entries(activeAgent.tools || {}).filter(([tool]) => tool !== "*"), [activeAgent]);
  const allowedDomains = useMemo(() => new Set(roleSummary?.domains || []), [roleSummary]);
  const completedEvent = useMemo(() => lastMatchingEvent(events, "completed"), [events]);
  const finalResult = completedEvent?.result || output || {};
  const researchEvidence = finalResult.research_evidence || [];
  const toolResults = finalResult.tool_results || [];
  const activeTaskId = activeTask?.task_id;
  const selectedPreviewState = responsePreviewState.taskId === activeTaskId ? responsePreviewState : null;
  const responsePreview = FINISHED_TASK_STATUSES.has(activeTask?.status) ? null : selectedPreviewState?.preview;
  const finishedPreviews = selectedPreviewState?.finishedPreviews;
  // 将任务快照与事件历史统一投影为状态、时间线和确认信息。
  const taskPresentation = useMemo(
    () => createTaskPresentation({ events, task: activeTask, responsePreview }),
    [activeTask, events, responsePreview],
  );
  const { modelCalls, toolCalls } = taskPresentation;
  const runningCall = latestRunningCall(modelCalls, toolCalls);
  const pendingConfirmation = taskPresentation.pendingConfirmation;
  const customerReport = createCustomerReport({ task: activeTask, result: completedEvent?.result ?? completedEvent });
  const showConfirmation = pendingConfirmation && streamState.state === "waiting" && !confirmationOutcome;
  const previewInCall = !showConfirmation && !customerReport && responsePreview?.state === "generating"
    && responsePreview.text && modelCalls.some((call) => call.id === responsePreview.stream_id && isCallRunning(call));
  const canSend = !activeTask || FINISHED_TASK_STATUSES.has(activeTask.status);
  const hasAccount = Boolean(auth.token && auth.user && auth.user.role !== "demo");
  const canUpload = hasAccount;
  const pendingAttachment = attachmentDraft === undefined ? activeTask?.attachment : attachmentDraft;
  const attachmentActionLabel = pendingAttachment ? "替换附件" : "添加附件";
  const attachmentExpired = pendingAttachment?.expired || (pendingAttachment?.expires_at
    && Date.parse(pendingAttachment.expires_at) <= Date.now());
  const submitLabel = activeTask ? "发送追问" : "发送消息";
  const conversationTurns = activeTask ? [...previousTurns, activeTask] : previousTurns;
  const isNewConversation = conversationTurns.length === 0;
  // 登录提示仅由访客主动操作触发，每次展示 5 秒后自动消失。
  useEffect(() => {
    if (!loginRequiredFor || hasAccount) return undefined;
    const timeoutId = window.setTimeout(() => setLoginRequiredFor(null), 5000);
    return () => window.clearTimeout(timeoutId);
  }, [loginRequiredFor, hasAccount]);
  // 打开控制台时建立访客会话，卸载时释放事件流连接。
  useEffect(() => {
    checkHealth();
    startGuestSession();
    return () => cancelActiveStream();
  }, []);

  useEffect(() => {
    followLatestRef.current = true;
    lastRunningCall.current = null;
    setFollowingLatest(true);
  }, [activeTaskId]);

  useEffect(() => {
    const messages = conversationMessages.current;
    if (!messages) return;
    if (followLatestRef.current) messages.scrollTop = messages.scrollHeight;
    if (runningCall && runningCall !== lastRunningCall.current) {
      const card = messages.querySelector(`[data-running-call="${CSS.escape(runningCall)}"]`);
      if (card) {
        const viewport = messages.getBoundingClientRect();
        const bounds = card.getBoundingClientRect();
        if (bounds.top < viewport.top || bounds.height > messages.clientHeight) {
          messages.scrollTop += bounds.top - viewport.top;
        } else if (bounds.bottom > viewport.bottom) {
          messages.scrollTop += bounds.bottom - viewport.bottom;
        }
      }
    }
    lastRunningCall.current = runningCall;
  }, [activeTaskId, activeTask?.status, customerReport?.text, responsePreview?.text, showConfirmation,
    taskPresentation.activityMessage, modelCalls, toolCalls, runningCall, finishedPreviews]);

  function handleConversationScroll(event) {
    const following = isNearConversationBottom(event.currentTarget);
    followLatestRef.current = following;
    setFollowingLatest(following);
  }

  function returnToLatest() {
    followLatestRef.current = true;
    setFollowingLatest(true);
    const messages = conversationMessages.current;
    // Direct scrolling keeps keyboard actions immediate and respects reduced motion.
    if (messages) {
      messages.scrollTop = messages.scrollHeight;
      messages.focus({ preventScroll: true });
    }
  }

  function updateResponsePreview(update) {
    const next = reduceResponsePreview(previewStateRef.current, update);
    if (next === previewStateRef.current) return;
    previewStateRef.current = next;
    setResponsePreviewState(next);
  }

  function resetResponsePreview(task = null, restoredEvents = []) {
    let next = createResponsePreviewState(task?.task_id);
    for (const event of restoredEvents) {
      next = reduceResponsePreview(next, { type: "event", task_id: task.task_id, event: { ...event, task_status: task.status } });
    }
    if (task) next = reduceResponsePreview(next, { type: "status", task_id: task.task_id, status: task.status });
    previewStateRef.current = next;
    setResponsePreviewState(next);
  }

  useEffect(() => {
    const shell = consoleShell.current;
    const viewport = window.visualViewport;
    if (!shell || !viewport) return;
    function resizeChat() {
      shell.style.setProperty("--chat-viewport-height", `${viewport.height}px`);
      shell.style.setProperty("--chat-viewport-top", `${viewport.offsetTop}px`);
    }
    resizeChat();
    viewport.addEventListener("resize", resizeChat);
    viewport.addEventListener("scroll", resizeChat);
    return () => {
      viewport.removeEventListener("resize", resizeChat);
      viewport.removeEventListener("scroll", resizeChat);
    };
  }, [auth.state]);

  // 只对当前会话提示重新登录，避免旧请求影响新会话。
  function requireReauthentication(token) {
    setAuth((current) => {
      if (current.state !== "signed_in" || current.token !== token || current.sessionExpired) {
        return current;
      }
      return { ...current, sessionExpired: true };
    });
  }

  // 为接口请求附加认证信息，并统一解析响应及错误。
  async function request(path, options = {}, tokenOverride = "") {
    const headers = { ...(options.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
      ...(options.headers || {}) };
    const token = tokenOverride || auth.token;
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    const response = await fetch(path, { ...options, headers });
    const body = await readJsonResponse(response);
    if (!response.ok) {
      const error = responseError(body, response.status);
      if (token && response.status === 401 && error.code === "AUTH_UNAUTHORIZED") {
        requireReauthentication(token);
        error.message = SESSION_EXPIRED_MESSAGE;
      }
      throw error;
    }
    return body || {};
  }

  // 查询后端健康状态并更新服务状态标记。
  async function checkHealth() {
    try {
      const body = await request("/api/v1/health", { method: "GET" });
      setHealth({ text: body.status || "ok", state: "ok" });
    } catch {
      setHealth({ text: "Unavailable", state: "error" });
    }
  }

  async function startGuestSession() {
    if (guestConnecting.current) return;
    guestConnecting.current = true;
    setShowLogin(false);
    setAuth({ token: "", user: null, state: "guest_connecting", pill: "正在连接" });
    setComposerError("");
    try {
      let token = readGuestToken();
      let user;
      if (token) {
        try {
          user = await request("/api/v1/auth/me", { method: "GET" }, token);
        } catch (error) {
          if (error.code !== "AUTH_UNAUTHORIZED") throw error;
        }
        if (user?.role !== "demo") {
          rememberGuestToken(null);
          token = null;
        }
      }
      if (!token) {
        try {
          const body = await request("/api/v1/auth/demo/session", { method: "POST" });
          token = body.access_token;
        } catch (error) {
          if (error.code !== "NOT_FOUND") throw error;
          setGuestEnabled(false);
          setShowLogin(true);
          setAuth({ token: "", user: null, state: "signed_out", pill: "未登录" });
          return;
        }
        user = await request("/api/v1/auth/me", { method: "GET" }, token);
        rememberGuestToken(token);
      }
      await loadAgentProfiles(token);
      await loadServerTasks(token).catch(() => null);
      setAuth({ token, user, state: "signed_in", pill: "会话已连接" });
    } catch {
      setAuth({ token: "", user: null, state: "guest_error", pill: "连接失败" });
    } finally {
      guestConnecting.current = false;
    }
  }

  // 加载当前角色可用的 Agent、权限摘要和默认选项。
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

  // 提交登录凭据，再加载用户、Agent、最近任务与运行状态。
  async function handleLogin(event) {
    event.preventDefault();
    try {
      setAuth((current) => ({ ...current, state: "signing_in", pill: "登录中" }));
      const body = await request("/api/v1/auth/login", {
        method: "POST",
        body: JSON.stringify(credentials),
      });
      const user = await request("/api/v1/auth/me", { method: "GET" }, body.access_token);
      const profileResponse = await loadAgentProfiles(body.access_token);
      await loadServerTasks(body.access_token).catch(() => null);
      await refreshRuntimeStatus(body.access_token);
      setOutput({ user, agents: profileResponse.agents, role: profileResponse.role });
      setCredentials((current) => ({ ...current, password: "" }));
      setAuth({ token: body.access_token, user, state: "signed_in", pill: "已登录" });
      setLoginRequiredFor(null);
      setShowLogin(false);
    } catch (error) {
      setAuth((current) => ({ ...current, state: "error", pill: "登录失败" }));
      setOutput({ error: String(error.message || error) });
    }
  }

  // 关闭事件连接并清理当前会话在页面中的任务和权限。
  function handleLogout() {
    composerOperation.current = null;
    historyRequest.current = null;
    confirmationInFlight.current = null;
    cancelActiveStream();
    setShowLogin(true);
    setAuth({ token: "", user: null, state: "signed_out", pill: "未登录" });
    setRoleSummary(null);
    setAgents(FALLBACK_AGENTS);
    setAgentName("general");
    setEvents([]);
    setOutput({});
    setActiveTask(null);
    resetResponsePreview();
    setPreviousTurns([]);
    setComposerError("");
    setComposerBusy(false);
    setConfirmationSubmitting(false);
    setConfirmationOutcome("");
    setMobileHistoryOpen(false);
    setQuery("");
    setAttachmentDraft(undefined);
    setLoginRequiredFor(null);
    setWebSearch(false);
    setUploadingAttachment(false);
    setRecentTasks([]);
    setStreamState({ text: "Idle", state: "idle" });
    setDiagnostics({});
    setRuntimeStatus(null);
    setRuntimeState({ text: "未加载", state: "idle" });
    setHighlightedStep("");
  }

  function openLoginWithDraft() {
    if (guestConnecting.current) return;
    handleLogout();
    setQuery(query);
  }

  // 停止当前事件追踪，并重置任务输入与结果展示。
  function resetTaskComposer() {
    if (composerOperation.current || confirmationInFlight.current) return;
    cancelActiveStream();
    setQuery("");
    setAttachmentDraft(undefined);
    setWebSearch(false);
    setLoginRequiredFor(null);
    setEvents([]);
    setOutput({});
    setActiveTask(null);
    resetResponsePreview();
    setPreviousTurns([]);
    setMobileHistoryOpen(false);
    setComposerError("");
    setStreamState({ text: "Idle", state: "idle" });
    setHighlightedStep("");
    setConfirmationOutcome("");
    setConfirmationSubmitting(false);
    queryInput.current?.focus();
  }

  // 每个会话保留最近一轮作为历史入口。
  function saveRecentTask(task) {
    setRecentTasks((current) => {
      const next = [task, ...current.filter((item) =>
        item.task_id !== task.task_id && (!task.session_id || task.session_id !== item.session_id)
      )].slice(0, 8);
      return next;
    });
  }

  // 加载当前身份的历史，忽略切换身份前尚未返回的请求。
  async function loadServerTasks(tokenOverride = auth.token) {
    if (!tokenOverride) {
      return null;
    }
    const pending = {};
    historyRequest.current = pending;
    const body = await request("/api/v1/code-agent/tasks?limit=8&latest_per_session=true", { method: "GET" }, tokenOverride);
    if (historyRequest.current === pending) setRecentTasks(body.tasks || []);
    return body;
  }

  // 在已登录状态下刷新运行信息，并展示权限或请求错误。
  async function refreshRuntimeStatus(tokenOverride = auth.token) {
    if (auth.user?.role === "demo") return null;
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

  function handleComposerKeyDown(event) {
    if (event.key !== "Enter" || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
    event.preventDefault();
    const input = event.currentTarget;
    if (input.readOnly) return;
    if (event.altKey) {
      const selectedLength = input.selectionEnd - input.selectionStart;
      if (input.value.length - selectedLength >= input.maxLength) return;
      input.setRangeText("\n", input.selectionStart, input.selectionEnd, "end");
      setQuery(input.value);
    } else if (!event.repeat) {
      input.form?.requestSubmit();
    }
  }

  // 在当前会话追加一轮，或从空白编辑器创建新会话。
  async function queueTask(event) {
    event.preventDefault();
    const question = query.trim();
    if (!auth.token || (!question && (webSearch || !pendingAttachment)) || attachmentExpired || !canSend || composerOperation.current) return;

    const operation = {};
    composerOperation.current = operation;
    setComposerBusy(true);
    setComposerError("");
    const parentId = activeTask?.task_id;
    const tasksPath = "/api/v1/code-agent/tasks";
    try {
      const agent = selectedAgentName(agentName);
      const requestBody = { query: question, agent, web_search: hasAccount && webSearch,
        operation_id: crypto.randomUUID() };
      if (attachmentDraft?.file) {
        const form = new FormData();
        form.append("file", attachmentDraft.file);
        setUploadingAttachment(true);
        const uploaded = await request("/api/v1/code-agent/files", { method: "POST", body: form });
        if (composerOperation.current !== operation) return;
        setUploadingAttachment(false);
        setAttachmentDraft(uploaded);
        requestBody.file_id = uploaded.file_id;
      } else if (attachmentDraft !== undefined) {
        requestBody.file_id = attachmentDraft?.file_id ?? null;
      }
      const body = await request(parentId ? `${tasksPath}/${encodeURIComponent(parentId)}/fork` : tasksPath, {
        method: "POST",
        body: JSON.stringify(requestBody),
      });
      if (composerOperation.current !== operation) return;
      const task = body.task;
      if (!task?.task_id) throw new Error("服务端未返回任务编号。");
      const history = body.previous_turns || [];
      setActiveTask({ ...task, query: task.query ?? question });
      resetResponsePreview(task);
      setPreviousTurns(history);
      setQuery("");
      setWebSearch(false);
      setAttachmentDraft(undefined);
      setEvents([]);
      setOutput(body);
      setConfirmationOutcome("");
      saveRecentTask({
        task_id: task.task_id,
        session_id: task.session_id,
        session_title: recentTasks.find((item) => item.session_id === task.session_id)?.session_title
          || history[0]?.query || task.attachment?.filename,
        query: task.query ?? question,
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
      refreshRuntimeStatus(auth.token).catch(() => {});
      autoStartTaskStream(task.task_id, auth.token);
    } catch (error) {
      if (composerOperation.current === operation) {
        setComposerError(String(error.message || error));
      }
    } finally {
      if (composerOperation.current === operation) {
        composerOperation.current = null;
        setComposerBusy(false);
        setUploadingAttachment(false);
      }
    }
  }

  // 替换旧连接，并从指定事件序号开始追踪任务。
  function autoStartTaskStream(taskId, token, afterSequence = 0) {
    cancelActiveStream();
    setStreamState({ text: "Connecting", state: "running" });
    streamTaskEvents(taskId, token || auth.token, afterSequence);
  }

  // 恢复任务快照与首批历史事件，然后继续回放剩余事件。
  async function restoreTaskFromServer(taskId) {
    if (!auth.token || composerOperation.current || confirmationInFlight.current) return;
    const operation = {};
    composerOperation.current = operation;
    setComposerBusy(true);
    setComposerError("");
    try {
      const path = `/api/v1/code-agent/tasks/${encodeURIComponent(taskId)}`;
      const [snapshot, eventResponse] = await Promise.all([request(path), request(`${path}/events`)]);
      if (composerOperation.current !== operation) return;
      const restoredEvents = (eventResponse.events || []).map(normalizeTaskEvent);
      const task = snapshot.task;
      if (!task?.task_id) throw new Error("服务端未返回任务快照。");
      setActiveTask(task);
      resetResponsePreview(task, restoredEvents);
      setMobileHistoryOpen(false);
      setAttachmentDraft(undefined);
      setWebSearch(false);
      setLoginRequiredFor(null);
      setPreviousTurns(snapshot.previous_turns || []);
      if (agents.some((agent) => agent.name === task.agent)) setAgentName(task.agent);
      setQuery("");
      setEvents(restoredEvents);
      setOutput(snapshot);
      setConfirmationOutcome("");
      const lastSequence = lastPersistedSequence(restoredEvents);
      // REST 响应仅包含一页事件；暂停或已结束的任务也要继续回放其余历史。
      autoStartTaskStream(taskId, auth.token, lastSequence);
    } catch (error) {
      if (composerOperation.current === operation) setComposerError(String(error.message || error));
    } finally {
      if (composerOperation.current === operation) {
        composerOperation.current = null;
        setComposerBusy(false);
      }
    }
  }

  // 将任务事件流回调接入控制台状态、时间线和重连提示。
  function streamTaskEvents(taskId, token, afterSequence = 0) {
    let stream;
    stream = createWebSocketTaskStream({
      taskId,
      token,
      afterSequence,
      buildUrl: websocketUrl,
      onReady: () => setStreamState({ text: "Streaming", state: "running" }),
      onTaskEvent: (payload) => handleWebSocketTaskEvent(payload, taskId),
      onResponsePreview: updateResponsePreview,
      onTaskState: ({ status, streamState: nextState }) => {
        updateResponsePreview({ type: "status", task_id: taskId, status });
        setActiveTask((current) => current?.task_id === taskId ? { ...current, status } : current);
        setStreamState(nextState);
        updateRecentTaskStatus(taskId, status);
      },
      onReconnect: ({ attempt, afterSequence: resumeSequence }) => {
        setStreamState({ text: `Reconnecting (${attempt})`, state: "running" });
        appendEvent({
          event: "connection_retry",
          stage: "websocket",
          message: `连接中断，正在从事件序号 ${resumeSequence} 继续。`,
        });
      },
      onError: (error) => handleStreamError(error, stream, token),
      onEnd: (message) => {
        if (message.type === "stream_paused") setConfirmationOutcome("");
        finishActiveStream(stream);
      },
    });
    activeStream.current = stream;
    return stream;
  }

  // 追加实时事件，并处理回答、人工确认与任务终态。
  function handleWebSocketTaskEvent(payload, taskId) {
    if (previewStateRef.current.taskId !== taskId) return "continue";
    updateResponsePreview({ type: "event", task_id: taskId, event: payload });
    appendEvent(payload);
    if (payload.stage === "attachment" && ["completed", "failed"].includes(payload.event)) {
      const path = `/api/v1/code-agent/tasks/${encodeURIComponent(taskId)}`;
      request(path).then(({ task }) => {
        if (task) setActiveTask((current) => current?.task_id === taskId ? { ...current, ...task } : current);
      }).catch((error) => {
        if (activeStream.current?.taskId === taskId) setComposerError(String(error.message || error));
      });
    }
    if (["human_confirm_required", "waiting_confirmation"].includes(payload.event) && !payload.task_status) {
      setActiveTask((current) => ({ ...(current || {}), status: "waiting_confirmation" }));
      setStreamState({ text: "等待确认", state: "waiting" });
      updateRecentTaskStatus(taskId, "waiting_confirmation");
      return "pause";
    }
    if (payload.event === "completed" && (!payload.task_status || payload.task_status === "completed")) {
      setOutput(payload.result || payload);
      setStreamState({ text: "Completed", state: "ok" });
      setActiveTask((current) => current?.task_id === taskId ? { ...current, status: "completed" } : current);
      updateRecentTaskStatus(taskId, "completed");
      refreshRuntimeStatus(auth.token).catch(() => {});
      return "terminal";
    }
    if (payload.event === "failed" && (!payload.task_status || payload.task_status === "failed")) {
      setOutput(payload);
      setStreamState({ text: "Failed", state: "error" });
      setActiveTask((current) => current?.task_id === taskId ? { ...current, status: "failed" } : current);
      updateRecentTaskStatus(taskId, "failed");
      refreshRuntimeStatus(auth.token).catch(() => {});
      return "terminal";
    }
    return "continue";
  }

  // 同步当前任务在最近任务列表中的状态。
  function updateRecentTaskStatus(taskId, status) {
    setRecentTasks((current) => current.map((task) => (task.task_id === taskId ? { ...task, status } : task)));
  }

  // 仅处理当前连接的错误，记录中断信息并释放连接引用。
  function handleStreamError(error, stream, token) {
    if (activeStream.current !== stream) {
      return;
    }
    if (error.code === "AUTH_UNAUTHORIZED") {
      requireReauthentication(token);
      error.message = SESSION_EXPIRED_MESSAGE;
    }
    appendEvent({
      event: "connection_error",
      stage: "websocket",
      message: String(error.message || error || "WebSocket connection failed."),
    });
    setStreamState({ text: "Interrupted", state: "error" });
    updateResponsePreview({ type: "event", task_id: previewStateRef.current.taskId, event: { event: "model_response_error" } });
    finishActiveStream(stream);
  }

  // 清除当前事件流引用，并取消连接及后续重连。
  function cancelActiveStream() {
    if (activeStream.current) {
      const socket = activeStream.current;
      activeStream.current = null;
      socket.cancel("client_cancelled");
    }
  }

  // 事件流结束时，仅清除仍指向该流的活动引用。
  function finishActiveStream(stream = activeStream.current) {
    if (activeStream.current === stream) {
      activeStream.current = null;
    }
  }

  // 按持久化事件序号去重后追加时间线记录。
  function appendEvent(payload) {
    setEvents((current) => {
      const sequence = Number(payload.sequence) || 0;
      if (sequence > 0 && current.some((item) => Number(item.sequence) === sequence)) {
        return current;
      }
      return [...current, payload];
    });
  }

  // 防止重复提交确认，携带一次性令牌发送决定并恢复事件流。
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
    const operation = {};
    confirmationInFlight.current = operation;
    setConfirmationSubmitting(true);
    setComposerError("");
    try {
      const body = await request(`/api/v1/code-agent/tasks/${activeTask.task_id}/confirm`, {
        method: "POST",
        body: JSON.stringify({
          tool_call_id: pendingConfirmation.toolCallId,
          decision,
          confirmation_token: pendingConfirmation.confirmationToken,
        }),
      });
      if (confirmationInFlight.current !== operation) return;
      setConfirmationOutcome(decision);
      setActiveTask((current) => ({ ...(current || {}), status: body.task_status || "queued" }));
      appendEvent({
        event: "confirmation_submitted",
        stage: "confirmation",
        message: decision === "approve" ? "已批准执行，任务正在恢复。" : "已拒绝操作，任务正在安全收尾。",
        tool_call_id: pendingConfirmation.toolCallId,
      });
      setStreamState({ text: "恢复执行", state: "running" });
      // 确认提交后从已有最大序号续传，补齐恢复执行期间的事件。
      autoStartTaskStream(activeTask.task_id, auth.token, lastPersistedSequence(events));
    } catch {
      if (confirmationInFlight.current === operation) {
        setComposerError("确认操作未提交。该请求可能已处理或已经过期，请刷新任务状态。");
        setStreamState({ text: "确认失败", state: "error" });
      }
    } finally {
      if (confirmationInFlight.current === operation) {
        confirmationInFlight.current = null;
        setConfirmationSubmitting(false);
      }
    }
  }

  // 滚动到步骤对应的事件，并短暂高亮该步骤。
  function revealStepEvents(stepId) {
    if (!stepId) {
      return;
    }
    window.clearTimeout(highlightTimer.current);
    setHighlightedStep(stepId);
    requestAnimationFrame(() => {
      const target = document.querySelector(`.timeline-item[data-step-id="${CSS.escape(stepId)}"]`);
      target?.scrollIntoView({ behavior: "smooth", block: "center" });
    });
    highlightTimer.current = window.setTimeout(() => {
      setHighlightedStep((current) => (current === stepId ? "" : current));
    }, 2200);
  }

  // 校验登录与能力域权限后调用所选诊断接口。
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

  // 根据角色能力域或管理员身份判断诊断访问权限。
  function isDomainAllowed(domain) {
    if (!roleSummary) {
      return false;
    }
    return allowedDomains.has(domain) || roleSummary.name === "admin";
  }

  if (showLogin && auth.state !== "signed_in") {
    return (
      <LoginScreen
        credentials={credentials}
        auth={auth}
        health={health}
        output={output}
        onChangeCredentials={setCredentials}
        onSubmit={handleLogin}
        onRefreshHealth={checkHealth}
        onContinueGuest={guestEnabled ? startGuestSession : undefined}
      />
    );
  }

  return (
    <main className="agent-console-shell" ref={consoleShell}>
      <SessionExpiredDialog
        open={Boolean(auth.sessionExpired)}
        hasDraft={Boolean(query.trim() || attachmentDraft)}
        onDismiss={() => setAuth((current) => ({ ...current, sessionExpired: false }))}
        onLogin={handleLogout}
      />
      <header className="console-topbar">
        <ConsoleBrand />
        <nav className="mobile-chat-actions" aria-label="对话控制">
          <button type="button" className="text-button" aria-controls="session-sidebar"
            aria-expanded={mobileHistoryOpen} onClick={() => setMobileHistoryOpen((open) => !open)}>
            历史对话
          </button>
          <button type="button" className="text-button" disabled={composerBusy || confirmationSubmitting}
            onClick={resetTaskComposer}>新对话</button>
        </nav>
      </header>

      <section className="agent-console-grid">
        <aside className="session-sidebar" data-mobile-open={mobileHistoryOpen}
          id="session-sidebar" aria-label="会话控制">
          <ConsoleBrand />
          <button type="button" className="primary-action" disabled={composerBusy || confirmationSubmitting} onClick={resetTaskComposer}>
            <ConsoleIcon name="plus" /> 新建任务
          </button>

          <section className="sidebar-section">
            <div className="section-heading">
              <h2>历史对话</h2>
              <button type="button" className="history-refresh text-button" aria-label="刷新历史对话" title="刷新历史对话"
                disabled={!auth.token || composerBusy}
                onClick={() => loadServerTasks(auth.token).catch((error) => setComposerError(error.message))}>
                <ConsoleIcon name="refresh" />
              </button>
            </div>
            <div className="recent-list">
              {recentTasks.length === 0 ? (
                <div className="history-empty">
                  <span className="history-empty-icon"><ConsoleIcon name="folder" size={20} /></span>
                  <strong>暂无历史对话</strong>
                  <p>您的新对话将在这里显示</p>
                </div>
              ) : null}
              {recentTasks.map((task) => (
                <button
                  type="button"
                  className="recent-item"
                  aria-current={activeTask?.task_id === task.task_id ? "true" : undefined}
                  disabled={composerBusy || confirmationSubmitting}
                  key={task.task_id}
                  onClick={() => restoreTaskFromServer(task.task_id)}
                >
                  <strong>{task.session_title || task.query}</strong>
                  <span>{task.agent} - {task.status || "queued"}</span>
                </button>
              ))}
            </div>
          </section>

          <UserCluster auth={auth} roleSummary={roleSummary} onLogin={openLoginWithDraft} onLogout={handleLogout}>
            <div className="sidebar-agent">
              <label className="sr-only" htmlFor="agent-select">选择 Agent Profile</label>
              <select id="agent-select" value={agentName} title={activeAgent.description || "选择 Agent"}
                onChange={(event) => setAgentName(event.target.value)}>
                {agents.map((agent) => <option key={agent.name} value={agent.name}>{agent.name}</option>)}
              </select>
              <ConsoleIcon name="down" size={14} />
            </div>
          </UserCluster>
        </aside>

        <section className="conversation-panel" data-empty={isNewConversation} aria-labelledby="conversation-title">
          {isNewConversation ? (
            <div className="conversation-welcome">
              <span className="conversation-welcome-icon" aria-hidden="true">{">_"}</span>
              <h1 id="conversation-title">你好，今天想一起解决什么？</h1>
              <p>贴一段报错，或说说你想实现的功能。</p>
              {loginRequiredFor && !hasAccount ? (
                <LoginRequiredNotice feature={loginRequiredFor.feature}
                  disabled={auth.state === "guest_connecting"} onLogin={openLoginWithDraft} />
              ) : null}
            </div>
          ) : (
            <>
              <div className="conversation-heading" data-has-actions="false">
                <h1 className="conversation-title" id="conversation-title">任务对话</h1>
              </div>
              <div className="conversation-scroll-area">
              <div className="conversation-messages" id="conversation-messages" ref={conversationMessages} onScroll={handleConversationScroll} role="region" aria-label="对话消息" tabIndex={0}>
                {conversationTurns.map((turn) => {
                  const isActive = turn.task_id === activeTaskId;
                  const report = isActive ? customerReport : createCustomerReport({ task: turn });
                  return (
                    <ConversationTurn key={turn.task_id} query={turn.query || turn.attachment?.filename || "附件"}>
                      {isActive && (modelCalls.length || toolCalls.length) ? (
                        <ConversationCallCards
                          modelCalls={modelCalls}
                          toolCalls={toolCalls}
                          collapseVersion={0}
                          livePreview={previewInCall ? responsePreview : null}
                          finishedPreviews={finishedPreviews}
                        />
                      ) : null}
                      {report ? (
                        <>
                          <CustomerFormalReport report={report} />
                          <div className="conversation-delivery">
                            <ReportDownloadButton taskId={turn.task_id} report={report} request={request} />
                          </div>
                        </>
                      ) : isActive && showConfirmation ? (
                        <ConfirmationCard
                          pending={pendingConfirmation.card}
                          confirmationSubmitting={confirmationSubmitting}
                          onApprove={() => handleConfirmation("approve")}
                          onReject={() => handleConfirmation("reject")}
                        />
                      ) : isActive && !FINISHED_TASK_STATUSES.has(turn.status) ? (
                        <>
                          {responsePreview?.text && !previewInCall && !finishedPreviews?.has(responsePreview.stream_id) ? (
                            <ResponsePreview key={responsePreview.stream_id} preview={responsePreview} />
                          ) : null}
                          {!responsePreview?.text && !taskPresentation.hasActiveCall ? (
                            <div className="agent-activity agent-activity-current" role="status">
                              <span className="activity-pulse" aria-hidden="true" />
                              {taskPresentation.activityMessage}
                            </div>
                          ) : null}
                        </>
                      ) : (
                        <div className="message-bubble agent-answer" role="status">
                          {turn.status === "cancelled" ? "本轮对话已取消。"
                            : turn.status === "failed" ? (isActive ? taskPresentation.failureMessage : "本轮未能生成可交付的答复。")
                              : "本轮未能生成可交付的答复。"}
                        </div>
                      )}
                    </ConversationTurn>
                  );
                })}
              </div>
              {!followingLatest ? (
                <button type="button" className="return-to-latest" aria-controls="conversation-messages" onClick={returnToLatest}>
                  <span aria-hidden="true">↓ </span>回到最新
                </button>
              ) : null}
              </div>
            </>
          )}

          <form className="composer-bar" id="new-task" onSubmit={queueTask} aria-busy={composerBusy}>
            {!isNewConversation && loginRequiredFor && !hasAccount ? (
              <LoginRequiredNotice feature={loginRequiredFor.feature}
                disabled={auth.state === "guest_connecting"} onLogin={openLoginWithDraft} />
            ) : null}
            <label className="sr-only" htmlFor="query">工程问题</label>
            <textarea
              ref={queryInput}
              id="query"
              rows="1"
              maxLength={4000}
              enterKeyHint="send"
              value={query}
              readOnly={composerBusy}
              placeholder={activeTask ? "在当前对话中追问…" : "告诉 CodeAgent 你想做什么..."}
              onChange={(event) => setQuery(event.target.value)}
              onKeyDown={handleComposerKeyDown}
            />
            {auth.state === "guest_connecting" ? <p className="muted" role="status">正在连接访客会话…</p> : null}
            {auth.state === "guest_error" ? (
              <div>
                <span role="alert">暂时无法建立访客会话。</span>
                <button type="button" className="text-button" onClick={startGuestSession}>重试</button>
              </div>
            ) : null}
            {composerError ? <p className="muted" role="alert">{composerError}</p> : null}
            {pendingAttachment ? (
              <div className="composer-attachment">
                <span role="status">{uploadingAttachment ? "正在上传…" : pendingAttachment.filename || "已关联附件"}
                  {attachmentExpired ? "（已过期）" : ""}</span>
                <button type="button" disabled={composerBusy} onClick={() => {
                  setAttachmentDraft(null);
                  setComposerError("");
                }}>移除</button>
              </div>
            ) : null}
            <div className="composer-toolbar">
              {canUpload ? (
                  <input type="file" hidden ref={attachmentInput}
                    accept=".txt,.md,.log,.py,.js,.ts,.java,.go,.json,.yaml,.yml,.csv,.pdf,.docx,.xlsx,.zip"
                    onChange={(event) => {
                      const file = event.target.files?.[0];
                      event.target.value = "";
                      if (!file) return;
                      if (file.size > 20 * 1024 * 1024) {
                        setComposerError("单个附件不能超过 20 MiB。");
                        return;
                      }
                      setAttachmentDraft({ file, filename: file.name });
                      setComposerError("");
                    }} />
              ) : null}
                  <button
                    type="button"
                    className="composer-attach-button"
                    aria-label={attachmentActionLabel}
                    title={canUpload ? attachmentActionLabel : "添加附件（登录后可用）"}
                    disabled={(canUpload && !canSend) || composerBusy}
                    onClick={() => {
                      if (!canUpload) {
                        setLoginRequiredFor({ feature: "attachment" });
                        return;
                      }
                      attachmentInput.current?.click();
                    }}
                  >
                    <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none"
                      stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                      <path d="m21.44 11.05-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48" />
                    </svg>
                  </button>
              <button type="button" className="composer-web-toggle" role="switch" aria-checked={webSearch}
                title={hasAccount ? "本轮查询公开网页" : "联网检索（登录后可用）"}
                disabled={(hasAccount && !canSend) || composerBusy}
                onClick={() => {
                  if (!hasAccount) {
                    setLoginRequiredFor({ feature: "web" });
                    return;
                  }
                  setWebSearch((enabled) => !enabled);
                  setComposerError("");
                }}>
                <span className="composer-switch-track" aria-hidden="true" />
                联网检索
              </button>
              <button
                type="submit"
                className="composer-submit-button"
                aria-label={submitLabel}
                aria-keyshortcuts="Enter"
                title={canSend ? submitLabel : "当前任务结束后可继续追问"}
                disabled={!auth.token || (!query.trim() && (webSearch || !pendingAttachment)) || Boolean(attachmentExpired) || !canSend || composerBusy}
              >
                <ConsoleIcon name="send" size={21} />
              </button>
            </div>
          </form>
        </section>

        <aside
          className="execution-panel"
          aria-label="Agent Loop 执行记录"
          ref={executionPanel.panel}
          data-expanded={executionPanel.expanded}
          style={{ "--execution-width": `${executionPanel.width}px` }}
        >
          <button
            type="button"
            className="execution-rail"
            ref={executionPanel.rail}
            aria-controls="execution-content"
            aria-expanded={false}
            aria-disabled={executionPanel.forcedClosed}
            inert={executionPanel.expanded ? "" : undefined}
            title={executionPanel.forcedClosed ? "窗口宽度达到 1280px 时可展开" : "展开 Agent Loop 执行记录"}
            onClick={executionPanel.toggle}
          >
            <span className="sr-only">Agent Loop 执行记录，{activeTask ? taskPresentation.state.label : "等待任务"}，</span>
            <span className="execution-rail-count" data-kind="queue"><span>等待</span> <strong>{activeTask?.status === "queued" ? 1 : 0}</strong></span>
            <span className="execution-rail-count" data-kind="model"><span>模型</span> <strong>{modelCalls.length}</strong></span>
            <span className="execution-rail-count" data-kind="tool"><span>工具</span> <strong>{toolCalls.length}</strong></span>
            <span className="execution-rail-chevron" aria-hidden="true"><span className="disclosure-chevron" /></span>
          </button>
          <div className="execution-content" id="execution-content" inert={executionPanel.expanded ? undefined : ""}>
            <div className="section-heading">
              <div className="execution-heading">
                <h2 id="execution-title">Agent Loop 执行记录</h2>
                {activeTask?.task_id ? <p className="muted">Task {activeTask.task_id}</p> : null}
              </div>
              <button
                type="button"
                className="text-button execution-collapse"
                ref={executionPanel.collapseButton}
                aria-expanded={true}
                aria-controls="execution-content"
                onClick={executionPanel.toggle}
              >
                收起 <span className="disclosure-chevron" aria-hidden="true" />
              </button>
            </div>
            <span className={`stream-state ${streamState.state}`}>{streamState.text}</span>
            <div className="execution-loop-summary">
              <span>{taskPresentation.round ? `第 ${taskPresentation.round} 轮` : "等待任务"}</span>
              <span>{taskPresentation.modelCalls.length} 次模型调用</span>
              <span>{taskPresentation.toolCalls.length} 次工具调用</span>
            </div>
            <div className={`execution-current ${taskPresentation.state.tone}`} role="status">
              {activeTask ? taskPresentation.activityMessage : "提交问题后显示实际调用"}
            </div>
            <ToolCallList calls={taskPresentation.toolCalls} />
            {taskPresentation.contextTrust?.isSensitive ? (
              <div className="context-trust-badge" role="status">
                <strong>{taskPresentation.contextTrust.label}</strong>
                <span>{taskPresentation.contextTrust.boundaryToolName || "受控工具结果"}</span>
              </div>
            ) : null}
            <section aria-labelledby="timeline-title">
              <h3 id="timeline-title">事件时间线</h3>
              <ol className="timeline">
                {taskPresentation.timeline.length === 0 ? <li className="timeline-empty">暂无任务事件</li> : null}
                {taskPresentation.timeline.map((item, index) => {
                  const stepId = item.toolCallId || `turn-${item.turn || 0}`;
                  return (
                    <TimelineItem
                      payload={item}
                      stepId={stepId}
                      highlighted={Boolean(stepId) && highlightedStep === stepId}
                      key={eventKey(item, index)}
                    />
                  );
                })}
              </ol>
            </section>
            <div className="step-inspector-control" key={activeTaskId ?? ""}>
              <button type="button" className="step-inspector-trigger text-button" popovertarget="step-inspector-details">
                <span id="step-inspector-label">工具调用详情</span>
                <span className="muted">{taskPresentation.toolCalls.length} 次调用</span>
              </button>
              <section className="step-inspector" id="step-inspector-details" popover="auto" aria-labelledby="step-inspector-label">
                <StepInspectorPanel toolCalls={taskPresentation.toolCalls} highlightedStep={highlightedStep} onRevealStep={revealStepEvents} />
              </section>
            </div>
          </div>
          <div className="execution-resize execution-resize-left" {...executionPanel.resizeHandle("left")} />
          <div
            className="execution-resize execution-resize-right"
            title="向左拖动加宽，按住 Shift 向左拖动缩窄"
            {...executionPanel.resizeHandle("right")}
          />
        </aside>
      </section>
    </main>
  );
}

function LoginRequiredNotice({ feature, disabled, onLogin }) {
  return (
    <div className="welcome-login" role="status">
      <span className="welcome-login-icon" aria-hidden="true">i</span>
      <span>{feature === "attachment" ? "上传附件需要先登录账号" : "使用联网检索需要先登录账号"}</span>
      <button type="button" disabled={disabled} onClick={onLogin}>
        去登录 <ConsoleIcon name="right" size={14} />
      </button>
    </div>
  );
}

function SessionExpiredDialog({ open, hasDraft, onDismiss, onLogin }) {
  const dialogRef = useRef(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (open) {
      dialog.showModal();
    } else {
      dialog.close();
    }
  }, [open]);

  return (
    <dialog
      ref={dialogRef}
      className="session-expired-dialog"
      aria-labelledby="session-expired-title"
      aria-describedby="session-expired-description"
      onCancel={(event) => {
        event.preventDefault();
        onDismiss();
      }}
    >
      <h2 id="session-expired-title">登录已失效</h2>
      <p id="session-expired-description">
        请重新登录后再继续使用 CodeAgent。
        {hasDraft ? "前往登录会清除当前未发送的内容。" : null}
      </p>
      <div className="session-expired-actions">
        <button type="button" className="text-button" onClick={onDismiss}>暂不登录</button>
        <button type="button" onClick={onLogin}>前往登录</button>
      </div>
    </dialog>
  );
}

function ToolCallList({ calls }) {
  if (!calls.length) return null;
  return (
    <section className="call-preview-group" aria-label="工具调用预览">
      <h3>工具调用</h3>
      <ol className="tool-call-list">
        {[...calls].reverse().map((call) => (
          <li key={call.id} data-status={call.status}>
            <CallStatusDot tone={callTone(call.status)} />
            <code>{call.toolName}</code>
            <span>{call.statusLabel}</span>
            {call.elapsedMs != null || call.summary ? (
              <span className="tool-call-summary">{[
                call.elapsedMs != null ? `耗时 ${(call.elapsedMs / 1000).toFixed(1)}s` : "",
                call.summary,
              ].filter(Boolean).join(" · ")}</span>
            ) : null}
          </li>
        ))}
      </ol>
    </section>
  );
}

// 展示待批准操作的风险、参数、预算和确认按钮。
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

// 按实际工具调用展示状态，并关联事件定位操作。
function StepInspectorPanel({ toolCalls, highlightedStep, onRevealStep }) {
  return (
    <div className="step-inspector-panel">
      {!toolCalls.length ? <p className="muted">本轮尚未调用工具。</p> : null}
      <div className="step-card-list">
        {toolCalls.map((step) => (
          <article
            className="step-card has-event"
            data-step-id={step.id}
            data-highlighted={highlightedStep === step.id ? "true" : "false"}
            key={step.id}
          >
            <div className="step-card-header">
              <div>
                <code>{step.toolName}</code>
                <h3>{step.turn ? `第 ${step.turn} 轮` : "工具调用"}</h3>
              </div>
              <span className="step-status-muted">{step.statusLabel}</span>
            </div>
            <details className="step-detail">
              <summary>
                <span>查看完整信息</span>
              </summary>
              <pre>{safeJson(step)}</pre>
            </details>
            {step.sequence ? (
              <button
                type="button"
                className="text-button step-event-link"
                popovertarget="step-inspector-details"
                popovertargetaction="hide"
                onClick={() => onRevealStep(step.id)}
              >
                定位到时间线
              </button>
            ) : null}
          </article>
        ))}
      </div>
    </div>
  );
}

function ConversationTurn({ query, children }) {
  return (
    <>
      {query ? (
        <div className="message-row user-message">
          <div className="user-message-content">
            <span className="message-author">用户</span>
            <div className="message-bubble">{query}</div>
          </div>
          <div className="avatar" aria-hidden="true">U</div>
        </div>
      ) : null}
      <div className="message-row agent-message">
        <div className="avatar agent-avatar" aria-hidden="true">CA</div>
        <div className="agent-response">
          <span className="message-author">CodeAgent</span>
          {children}
        </div>
      </div>
    </>
  );
}

export function summaryButtonState(status) {
  return { disabled: status === "loading", showFallback: status === "error" };
}

export async function requestSummaryFile(request, taskId) {
  const result = await request(`/api/v1/code-agent/tasks/${encodeURIComponent(taskId)}/summary`, {
    method: "POST",
  });
  if (result.task_id !== taskId || typeof result.markdown !== "string" || !result.markdown.trim()) {
    throw new Error("总结内容无效");
  }
  return new File([result.markdown], `CodeAgent-总结-${taskId}.md`, { type: "text/markdown;charset=utf-8" });
}

export function ReportDownloadButton({ taskId, report, request }) {
  const [status, setStatus] = useState("idle");
  const pending = useRef(false);
  const { disabled, showFallback } = summaryButtonState(status);
  // A completed request belongs to this turn only. Ignore it after leaving the conversation.
  useEffect(() => () => { pending.current = false; }, []);

  async function downloadSummary() {
    if (pending.current) return;
    pending.current = true;
    setStatus("loading");
    try {
      const file = await requestSummaryFile(request, taskId);
      if (!pending.current) return;
      const link = document.createElement("a");
      link.download = file.name;
      const url = URL.createObjectURL(file);
      link.href = url;
      try {
        link.click();
      } finally {
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
      setStatus("success");
    } catch {
      if (pending.current) setStatus("error");
    } finally {
      pending.current = false;
    }
  }

  return (
    <div className="report-download">
      <button type="button" className="summary-button" disabled={disabled} aria-busy={disabled}
        onClick={downloadSummary}>
        <ConsoleIcon name="download" size={16} />
        {disabled ? "正在总结…" : "AI 总结并下载"}
      </button>
      {showFallback && (
        <span role="alert">
          AI 总结失败，请重试或
          <a href={`data:text/markdown;charset=utf-8,${encodeURIComponent(formatCustomerReportDownload(report))}`}
            download={`CodeAgent-报告-${taskId}.md`}>下载原始报告（Markdown）</a>
        </span>
      )}
    </div>
  );
}

function CustomerFormalReport({ report }) {
  return (
    <div className="customer-formal-report message-bubble agent-answer final-answer-card">
      <MarkdownAnswer text={report.text} />
    </div>
  );
}

// 展示诊断卡片列表及可展开的原始技术详情。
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

// 将单项诊断的状态和关键字段渲染为摘要卡片。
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

// 按诊断类型选取模型、队列、工具或通用字段摘要。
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

// 有内容时提供可展开的格式化 JSON 详情。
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

// 使用独立登录视觉设计，保留原有认证、访客和服务状态逻辑。
function LoginScreen({ credentials, auth, health, output, onChangeCredentials, onSubmit, onRefreshHealth, onContinueGuest }) {
  const [showPassword, setShowPassword] = useState(false);
  const signingIn = auth.state === "signing_in";
  const loginError = auth.state === "error" ? output.error || "登录失败，请检查账号密码或后端状态。" : "";
  const healthState = health.state === "ok" ? "ok" : health.state === "error" ? "error" : "checking";
  const healthText = healthState === "ok" ? "服务正常" : healthState === "error" ? "服务异常" : "检测中";

  return (
    <main className="entry-v2">

      <section className="entry-v2-auth" aria-labelledby="login-title">
        <div className="entry-v2-panel">
          <div className="entry-v2-mobile-logo" aria-hidden="true">
            <span className="entry-v2-logo-mark">CA</span>
            <strong>CodeAgent</strong>
          </div>
          <div className="entry-v2-card">
            <header className="entry-v2-card-head">
              <div>
                <p className="entry-v2-secure-label">Secure Entry</p>
                <h2 id="login-title">账号登录</h2>
              </div>
              <div className={`entry-v2-health entry-v2-health-${healthState}`} role="status" aria-live="polite">
                <span className="entry-v2-health-dot" aria-hidden="true" />
                <span>{healthText}</span>
              </div>
            </header>

            <form className="entry-v2-form" onSubmit={onSubmit}>
              <div className="entry-v2-field">
                <label htmlFor="username">用户名</label>
                <input id="username" name="username" type="text" value={credentials.username}
                  autoComplete="username" placeholder="请输入用户名" required
                  onChange={(event) => onChangeCredentials({ ...credentials, username: event.target.value })} />
              </div>
              <div className="entry-v2-field">
                <label htmlFor="password">密码</label>
                <div className="entry-v2-password-wrap">
                  <input id="password" name="password" type={showPassword ? "text" : "password"}
                    value={credentials.password} autoComplete="current-password"
                    placeholder="请输入密码" required
                    onChange={(event) => onChangeCredentials({ ...credentials, password: event.target.value })} />
                  <button className="entry-v2-password-toggle" type="button" disabled={signingIn}
                    aria-label={showPassword ? "隐藏密码" : "显示密码"}
                    aria-pressed={showPassword}
                    onClick={() => setShowPassword((current) => !current)}>
                    {showPassword ? (
                      <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none"
                        stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round">
                        <path d="m3 3 18 18" />
                        <path d="M10.6 5.1A10.9 10.9 0 0 1 12 5c4.5 0 8.3 2.9 9.5 7a10.9 10.9 0 0 1-4.2 5.3" />
                        <path d="M6.6 6.6A10.9 10.9 0 0 0 2.5 12c1.2 4.1 5 7 9.5 7 1 0 2-.1 2.9-.4" />
                        <path d="M10.6 10.6a2 2 0 0 0 2.8 2.8" />
                      </svg>
                    ) : (
                      <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none"
                        stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round">
                        <path d="M2.5 12C3.7 7.9 7.5 5 12 5s8.3 2.9 9.5 7c-1.2 4.1-5 7-9.5 7s-8.3-2.9-9.5-7Z" />
                        <circle cx="12" cy="12" r="3" />
                      </svg>
                    )}
                  </button>
                </div>
              </div>

              {loginError ? <div className="entry-v2-error" role="alert">{loginError}</div> : null}
              <button className="entry-v2-submit" type="submit" disabled={signingIn}>
                {signingIn ? "正在登录…" : "登录并加载权限"}
              </button>
            </form>

            {onContinueGuest ? (
              <button type="button" className="entry-v2-guest" disabled={signingIn} onClick={onContinueGuest}>
                继续以访客身份使用
              </button>
            ) : null}

            <footer className="entry-v2-card-foot">
              <span className={`entry-v2-auth-pill${auth.state === "error" ? " entry-v2-auth-pill-error" : ""}`}>
                {auth.pill}
              </span>
              <button className="entry-v2-refresh" type="button" onClick={onRefreshHealth}>
                <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24"
                  fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M20 11a8 8 0 0 0-14-5L3 9" />
                  <path d="M3 4v5h5" />
                  <path d="M4 13a8 8 0 0 0 14 5l3-3" />
                  <path d="M21 20v-5h-5" />
                </svg>
                刷新服务状态
              </button>
            </footer>
          </div>
          <p className="entry-v2-footnote entry-v2-footnote-desktop">仅限内部研发环境使用 · 请勿在非授权网络登录</p>
          <p className="entry-v2-footnote entry-v2-footnote-mobile">仅限授权用户使用 · 请勿共享登录凭据</p>
        </div>
      </section>
    </main>
  );
}

const CONSOLE_ICON_PATHS = {
  download: "M12 3v12m-5-5 5 5 5-5M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4",
  down: "m6 9 6 6 6-6",
  folder: "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z",
  plus: "M12 5v14M5 12h14",
  refresh: "M20 11a8 8 0 0 0-14-5L3 9m0-5v5h5m-4 4a8 8 0 0 0 14 5l3-3m-5 0h5v5",
  right: "m9 18 6-6-6-6",
  send: "m21 3-6.5 18-4-7.5L3 9.5 21 3ZM21 3 10.5 13.5",
  user: "M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2m12-12a4 4 0 1 1-8 0 4 4 0 0 1 8 0Z",
};

function ConsoleIcon({ name, size = 18 }) {
  return (
    <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none"
      stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
      <path d={CONSOLE_ICON_PATHS[name]} />
    </svg>
  );
}

function ConsoleBrand() {
  return (
    <div className="console-brand-lockup">
      <span className="console-brand-symbol" aria-hidden="true">CA</span>
      <div className="console-brand-type">
        <div><strong>CodeAgent</strong> <span className="console-version">v1.0.0</span></div>
        <small>Enterprise Console</small>
      </div>
    </div>
  );
}

function UserCluster({ auth, roleSummary, onLogin, onLogout, children }) {
  const accountSignedIn = auth.state === "signed_in" && auth.user?.role !== "demo";
  return (
    <section className="user-cluster" aria-label="当前用户">
      <div className="user-identity">
        <span className="user-avatar"><ConsoleIcon name="user" /></span>
        <div className="user-meta">
          <strong>{accountSignedIn ? auth.user.username : "访客"}</strong>
          <span className="user-connection" data-connected={auth.state === "signed_in"}>
            {accountSignedIn ? roleSummary?.name || auth.user.role : auth.pill}
          </span>
        </div>
      </div>
      {children}
      <button type="button" className="account-action text-button" disabled={auth.state === "guest_connecting"}
        onClick={accountSignedIn ? onLogout : onLogin}>
        {accountSignedIn ? "退出" : "账号登录"}
      </button>
    </section>
  );
}

// 展示单个事件的阶段、序号、消息与工具名称。
function TimelineItem({ payload, stepId, highlighted }) {
  const eventLabel = payload.event === "verification_failed" ? "答复审核" : payload.event || "message";
  return (
    <li className={`timeline-item ${payload.event || "message"} ${highlighted ? "highlighted" : ""}`} data-step-id={stepId}>
      <span className="timeline-marker" />
      <div className="timeline-body">
        <div className="timeline-meta">
          #{payload.sequence || "-"} {payload.stage || "workflow"} · {eventLabel}
        </div>
        <div className="timeline-message">{payload.message || "任务状态已更新。"}</div>
        {payload.toolName ? <span className="timeline-tool">{payload.toolName}</span> : null}
      </div>
    </li>
  );
}

// 汇总证据质量、检索轮次、引用、缺口与冲突。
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
