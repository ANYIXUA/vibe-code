# CodeAgent Console Layout Design

## Goal

把现有 `/console/` 改成参考页面风格的深色三栏工作台，同时保留真实 CodeAgent 登录、任务提交、SSE 事件、客户报告和后端任务恢复能力。

## Approved Layout

页面采用顶部栏加三栏主体：

- 左侧为会话控制区：新建任务、历史任务、Agent/RAG 模式切换、Agent Profile、报告模式、本次会话摘要。
- 中间为真实任务工作台：用户问题、Agent 执行过程、客户可读报告、底部任务输入框。
- 右侧为执行步骤信息栏：按步骤展示 `planner`、`retrieval`、`code_analyst`、`tool_executor`、`reviewer`、`writer` 等事件摘要，每张卡右下角有“查看完整信息”按钮，可展开该步骤完整 payload。

## Behavior

- `Agent` 模式默认走现有完整 CodeAgent 任务链路。
- `RAG` 模式先作为前端模式选择入口保留，提交仍复用现有任务接口，界面文案强调检索/证据/回答链路。
- 左侧不再展示“可访问能力域”和“数据隔离状态”。
- 右侧不再展示权限矩阵、运行态和诊断三行面板，改为步骤执行信息列表。
- 客户可读报告继续保持正式文本，只展示处理过程和最终结果，不直接暴露 JSON。

## Visual Direction

整体采用参考页的深色企业控制台风格：深夜蓝背景、靛蓝主操作、绿色表示运行、琥珀色表示风险或待确认。卡片半径保持 8px 或以下，信息密度偏工作台，不做营销式英雄区。

## Accessibility

- 模式选择使用 `role="tablist"` / `role="tab"`。
- 步骤详情使用原生 `details`，按钮文案明确为“查看完整信息”。
- 输入框保留可关联标签。
- 焦点态必须可见，颜色不作为唯一状态表达。
