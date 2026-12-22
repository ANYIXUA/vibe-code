import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import MarkdownAnswer from "./MarkdownAnswer.jsx";

const RUNNING_STATUSES = new Set(["running", "waiting", "responding", "streaming"]);
const SUCCESS_STATUSES = new Set(["succeeded", "tool_requested"]);
const FAILED_STATUSES = new Set(["failed", "timeout", "permission_denied", "invalid_arguments"]);

export function isCallRunning(call) {
  return RUNNING_STATUSES.has(call.status);
}

export function isCallFinished(call) {
  return !isCallRunning(call) && call.status !== "waiting_confirmation";
}

export function callTone(status) {
  if (RUNNING_STATUSES.has(status)) return "running";
  if (SUCCESS_STATUSES.has(status)) return "success";
  if (FAILED_STATUSES.has(status)) return "danger";
  return status === "waiting_confirmation" ? "waiting" : "idle";
}

export function latestRunningCall(modelCalls, toolCalls) {
  const model = modelCalls.findLast(isCallRunning);
  const tool = toolCalls.findLast(isCallRunning);
  if (model && (!tool || Date.parse(model.startedAt) > Date.parse(tool.startedAt))) {
    return `model:${model.id}`;
  }
  return tool ? `tool:${tool.id}` : null;
}

export function CallStatusDot({ tone }) {
  return <span className="call-status-dot" data-tone={tone} aria-hidden="true" />;
}

export function ConversationCallCards({ modelCalls, toolCalls, collapseVersion, livePreview, finishedPreviews }) {
  return (
    <div className="agent-activity call-previews">
      <CallCardGroup
        kind="model"
        title="模型调用"
        calls={modelCalls}
        collapseVersion={collapseVersion}
        livePreview={livePreview}
        finishedPreviews={finishedPreviews}
      />
      <CallCardGroup kind="tool" title="工具调用" calls={toolCalls} collapseVersion={collapseVersion} />
    </div>
  );
}

function CallCardGroup({ kind, title, calls, collapseVersion, livePreview, finishedPreviews }) {
  if (!calls.length) return null;
  return (
    <section className="call-preview-group" aria-label={`${title}预览`}>
      <h3>{title}</h3>
      <ol className="call-card-list">
        {[...calls].reverse().map((call) => (
          <CallCard
            key={call.id}
            kind={kind}
            call={call}
            collapseVersion={collapseVersion}
            preview={finishedPreviews?.get(call.id) ?? (call.id === livePreview?.stream_id ? livePreview : null)}
          />
        ))}
      </ol>
    </section>
  );
}

export function buildCallDetails(call, running) {
  return [
    call.attempt > 1 ? `第 ${call.attempt} 次尝试` : "",
    call.firstTokenLabel,
    running && call.timeoutMs != null ? `时限 ${Math.ceil(call.timeoutMs / 1000)}s` : "",
    call.maxOutputTokens != null ? `输出上限 ${call.maxOutputTokens} Token` : "",
  ].filter(Boolean).join(" · ");
}

export function isCallExpandable(call, preview) {
  return Boolean(call.summary?.trim() || preview?.text?.trim());
}

function CallCard({ kind, call, collapseVersion, preview }) {
  const bodyId = useId();
  const header = useRef(null);
  const body = useRef(null);
  const [override, setOverride] = useState(null);
  const running = isCallRunning(call);
  const finished = isCallFinished(call);
  const phase = running ? "running" : finished ? "finished" : "pending";
  const hasOverride = override?.phase === phase && (!finished || override.version === collapseVersion);
  const expandable = isCallExpandable(call, preview);
  const expanded = expandable && (hasOverride ? override.expanded : running);
  const Header = expandable ? "button" : "div";
  const name = kind === "model" ? call.model || "模型" : call.toolName;
  const startedAt = Date.parse(call.startedAt);
  const elapsed = useCallElapsed(startedAt, running, call.elapsedMs);
  const duration = elapsed != null ? `${(elapsed / 1000).toFixed(running ? 0 : 1)}s` : "";
  const round = call.turn ? `第${call.turn}轮` : "";
  const details = buildCallDetails(call, running);

  useLayoutEffect(() => {
    if (!expanded && body.current?.contains(document.activeElement)) {
      header.current.focus({ preventScroll: true });
    }
  }, [expanded]);

  return (
    <li className="call-card" data-open={expanded} data-running-call={running ? `${kind}:${call.id}` : undefined}>
      <Header
        type={expandable ? "button" : undefined}
        className={expandable ? "call-card-header call-card-toggle" : "call-card-header"}
        ref={header}
        aria-expanded={expandable ? expanded : undefined}
        aria-controls={expandable ? bodyId : undefined}
        onClick={expandable ? () => setOverride({ phase, expanded: !expanded, version: collapseVersion }) : undefined}
      >
        <CallStatusDot tone={callTone(call.status)} />
        <code className="call-card-name" title={name}>{name}</code>
        <span className="call-card-status" title={call.statusLabel}>{call.statusLabel}</span>
        <span className="call-card-metrics">
          {round}{round && duration ? " · " : ""}
          {duration ? <><span className="call-card-time-label">{running ? "已用" : "耗时"} </span>{duration}</> : null}
        </span>
        {expandable ? <span className="disclosure-chevron" aria-hidden="true" /> : null}
        {details ? <span className="call-card-details">{details}</span> : null}
      </Header>
      {expandable && <div className="call-card-expansion" id={bodyId} inert={expanded ? undefined : ""}>
        <div className="call-card-clip">
          <div
            className="call-card-body"
            ref={body}
            role="region"
            aria-label={`${name} 调用详情`}
            tabIndex={0}
            onClick={(event) => event.stopPropagation()}
          >
            {call.summary?.trim() ? <MarkdownAnswer text={call.summary} /> : null}
            {preview?.text?.trim() ? <ResponsePreview preview={preview} /> : null}
          </div>
        </div>
      </div>}
    </li>
  );
}

const PREVIEW_LABELS = {
  generating: "正在生成 · 答复预览",
  received: "正在验证 · 答复预览",
  correcting: "未通过校验 · 答复预览",
  interrupted: "未采纳 · 答复预览",
  verified: "答复预览",
};

export function ResponsePreview({ preview }) {
  const viewport = useRef(null);
  const previousBottom = useRef(0);
  const live = preview.state === "generating" || preview.state === "received";
  const followIfAtBottom = useCallback(() => {
    const element = viewport.current;
    const bottom = element.scrollHeight - element.clientHeight;
    // A scroll event may still be queued when the next model frame is committed.
    if (element.scrollTop >= previousBottom.current - 1) element.scrollTop = bottom;
    previousBottom.current = bottom;
  }, []);
  useLayoutEffect(() => {
    if (live) followIfAtBottom();
  }, [live, followIfAtBottom, preview.text]);
  useLayoutEffect(() => {
    if (!live) return;
    const element = viewport.current;
    const observer = new ResizeObserver(followIfAtBottom);
    observer.observe(element);
    observer.observe(element.firstElementChild);
    return () => observer.disconnect();
  }, [live, followIfAtBottom]);

  return (
    <section className="response-preview" aria-label={PREVIEW_LABELS[preview.state]} aria-live="off">
      <p className="response-preview-label">{PREVIEW_LABELS[preview.state]}</p>
      <div className="response-preview-text" role="region" aria-label="答复预览正文" tabIndex={0} ref={viewport}>
        <MarkdownAnswer text={preview.text} />
      </div>
      {preview.truncated ? <p className="response-preview-note">预览已达到显示上限。</p> : null}
    </section>
  );
}

function useCallElapsed(startedAt, running, recordedElapsed) {
  const [now, setNow] = useState(Date.now);
  const ticking = running && Number.isFinite(startedAt);

  useEffect(() => {
    if (!ticking) return;
    setNow(Date.now());
    const interval = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(interval);
  }, [ticking, startedAt]);

  return ticking ? Math.max(0, now - startedAt) : recordedElapsed;
}
