# CodeAgent Console Layout Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将 `frontend/console` 改造成参考页风格的三栏深色工作台，并新增 Agent/RAG 模式选择与右侧执行步骤信息栏。

**Architecture:** 只修改 React 控制台前端和现有静态结构测试。业务请求仍使用当前登录、任务提交、SSE 和恢复接口。新增的 UI 状态保持在 `App.jsx` 内，步骤卡片从已有 `events` 派生。

**Tech Stack:** React 18, Vite, plain CSS, Python static source tests, `npm.cmd run build`.

## Global Constraints

- 不改后端任务接口。
- 不展示原始 JSON 到客户可读报告区域。
- 左侧移除能力域与数据隔离展示。
- 右侧只展示执行步骤信息卡，每卡右下角提供“查看完整信息”。
- 保持键盘可访问和可见焦点态。

---

### Task 1: Add Layout Guard Tests

**Files:**
- Modify: `tests/test_console_progress_page.py`

**Interfaces:**
- Consumes: source strings from `frontend/console/src/App.jsx` and `frontend/console/src/styles.css`.
- Produces: failing assertions for `work-mode-tabs`, `step-inspector`, and dark shell classes.

- [ ] Add a static test that asserts the console exposes Agent/RAG mode tabs, no longer renders `domain-list` in the signed-in shell, and contains `StepInspectorPanel`.
- [ ] Run `python -m pytest tests/test_console_progress_page.py -q` and confirm the new test fails before implementation.

### Task 2: Implement UI Structure

**Files:**
- Modify: `frontend/console/src/App.jsx`

**Interfaces:**
- Produces: `workMode`, `resetTaskComposer()`, `buildStepCards(events, finalResult)`, `StepInspectorPanel`, and `WorkModeTabs`.

- [ ] Add `workMode` state with `agent` default.
- [ ] Replace left identity/permission blocks with session controls, mode tabs, report mode selector, and session summary.
- [ ] Replace rightbar panels with `StepInspectorPanel`.
- [ ] Preserve existing task submission, task restore, report adapter, and diagnostics functions.

### Task 3: Implement Visual System

**Files:**
- Modify: `frontend/console/src/styles.css`

**Interfaces:**
- Consumes: classes emitted by `App.jsx`.
- Produces: deep enterprise console layout matching the approved design.

- [ ] Convert product shell, sidebar, panels, timeline, report, and inspector cards to dark three-column layout.
- [ ] Add responsive behavior for tablet/mobile.
- [ ] Keep focus styles visible and buttons sized predictably.

### Task 4: Build And Verify

**Files:**
- Modify generated build output under `app/static/console`.

**Interfaces:**
- Consumes: Vite build output.
- Produces: refreshed static console assets.

- [ ] Run targeted pytest for console tests.
- [ ] Run `npm.cmd run build` in `frontend/console`.
- [ ] Run a browser/screenshot verification if local server startup is available.
