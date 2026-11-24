// 统一模型调用与工具调用卡片的展开状态，供按钮和卡片共同使用。
export const RUNNING_STATUSES = new Set(["running", "waiting", "responding", "streaming"]);

export function isCallRunning(call) {
  return RUNNING_STATUSES.has(call.status);
}

export function isCallFinished(call) {
  return !isCallRunning(call) && call.status !== "waiting_confirmation";
}

export function describeCall(kind, call) {
  const running = isCallRunning(call);
  return {
    key: kind + ":" + call.id,
    phase: running ? "running" : isCallFinished(call) ? "finished" : "pending",
    defaultExpanded: running,
  };
}

export function isCallExpanded(overrides, descriptor) {
  const override = overrides[descriptor.key];
  return override?.phase === descriptor.phase ? override.expanded : descriptor.defaultExpanded;
}

export function toggleCallCard(overrides, descriptor) {
  return {
    ...overrides,
    [descriptor.key]: {
      phase: descriptor.phase,
      expanded: !isCallExpanded(overrides, descriptor),
    },
  };
}

export function collapseAllCallCards(overrides, descriptors) {
  const next = { ...overrides };
  let changed = false;
  for (const descriptor of descriptors) {
    if (isCallExpanded(overrides, descriptor)) {
      next[descriptor.key] = { phase: descriptor.phase, expanded: false };
      changed = true;
    }
  }
  return changed ? next : overrides;
}
