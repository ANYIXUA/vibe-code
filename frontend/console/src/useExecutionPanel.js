import { useEffect, useLayoutEffect, useRef, useState } from "react";

const STORAGE_KEY = "codeagent.executionPanel";
const NARROW_VIEWPORT = "(width < 1280px)";
const DEFAULT_WIDTH = 340;
const MIN_WIDTH = 280;
const MAX_WIDTH = 480;

function clampWidth(width) {
  return Math.min(MAX_WIDTH, Math.max(MIN_WIDTH, Math.round(width)));
}

function readPreference() {
  try {
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY));
    return {
      expanded: saved?.expanded === true,
      width: Number.isFinite(saved?.width) ? clampWidth(saved.width) : DEFAULT_WIDTH,
    };
  } catch {
    return { expanded: false, width: DEFAULT_WIDTH };
  }
}

export function useExecutionPanel() {
  const [preference, setPreference] = useState(readPreference);
  const [forcedClosed, setForcedClosed] = useState(() => window.matchMedia(NARROW_VIEWPORT).matches);
  const expanded = preference.expanded && !forcedClosed;
  const panel = useRef(null);
  const rail = useRef(null);
  const collapseButton = useRef(null);
  const moveFocus = useRef(false);
  const drag = useRef(null);

  useEffect(() => {
    const media = window.matchMedia(NARROW_VIEWPORT);
    function onChange() {
      moveFocus.current = panel.current?.contains(document.activeElement);
      setForcedClosed(media.matches);
    }
    media.addEventListener("change", onChange);
    setForcedClosed(media.matches);
    return () => media.removeEventListener("change", onChange);
  }, []);

  useEffect(() => {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(preference));
    } catch {
      // 存储受限时，当前页面仍可调整面板。
    }
  }, [preference]);

  useLayoutEffect(() => {
    if (!expanded) {
      panel.current?.querySelector(":popover-open")?.hidePopover();
    }
    if (moveFocus.current) {
      (expanded ? collapseButton : rail).current?.focus({ preventScroll: true });
      moveFocus.current = false;
    }
  }, [expanded, forcedClosed]);

  function toggle() {
    if (forcedClosed) return;
    moveFocus.current = true;
    setPreference((current) => ({ ...current, expanded: !current.expanded }));
  }

  function setWidth(width) {
    setPreference((current) => ({ ...current, width: clampWidth(width) }));
  }

  function finishResize(event) {
    if (drag.current?.pointerId !== event.pointerId) return;
    setWidth(drag.current.width);
    drag.current = null;
    if (panel.current) delete panel.current.dataset.resizing;
  }

  function resizeHandle(side) {
    return {
      role: "separator",
      tabIndex: expanded ? 0 : -1,
      hidden: !expanded,
      "aria-label": "调整执行记录宽度",
      "aria-controls": "execution-content",
      "aria-orientation": "vertical",
      "aria-valuemin": MIN_WIDTH,
      "aria-valuemax": MAX_WIDTH,
      "aria-valuenow": preference.width,
      onPointerDown(event) {
        if (!event.isPrimary || event.button !== 0 || drag.current || !expanded) return;
        event.preventDefault();
        event.currentTarget.setPointerCapture(event.pointerId);
        // 面板贴右对齐，右侧手柄可按住 Shift 向左缩窄。
        drag.current = {
          pointerId: event.pointerId,
          startX: event.clientX,
          startWidth: preference.width,
          width: preference.width,
          direction: side === "right" && event.shiftKey ? 1 : -1,
        };
        panel.current.dataset.resizing = "";
      },
      onPointerMove(event) {
        const active = drag.current;
        if (active?.pointerId !== event.pointerId || !expanded) return;
        const width = clampWidth(active.startWidth + (event.clientX - active.startX) * active.direction);
        if (width === active.width) return;
        active.width = width;
        panel.current.style.setProperty("--execution-width", `${width}px`);
      },
      onPointerUp: finishResize,
      onPointerCancel: finishResize,
      onLostPointerCapture: finishResize,
      onKeyDown(event) {
        if (event.key === "ArrowLeft") setWidth(preference.width + 10);
        else if (event.key === "ArrowRight") setWidth(preference.width - 10);
        else if (event.key === "Home") setWidth(MIN_WIDTH);
        else if (event.key === "End") setWidth(MAX_WIDTH);
        else return;
        event.preventDefault();
      },
    };
  }

  return { expanded, forcedClosed, width: preference.width, panel, rail, collapseButton, toggle, resizeHandle };
}
