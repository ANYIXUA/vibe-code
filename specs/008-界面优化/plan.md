# Plan：技术方案与测试策略

## 现状定位
- frontend/console/src/CallCards.jsx：CallCard 组件，
  details 拼接在组件内，卡片体三元渲染 summary/details。
- frontend/console/src/App.jsx：ReportDownloadButton，
  data URI 直接下载 formatCustomerReportDownload(report)。
- 测试运行器：frontend/console/package.json 的
  "test": "node --test src/*.test.js"，已有 4 个测试文件。

## 方案
1. 抽纯函数（可测性）：details 拼接 → buildCallDetails(call, running)；
   可展开判定 → isCallExpandable(call, preview)；
   总结输入组装 → buildSummaryInput(turns, reportText)；
   按钮状态机 → 纯 reducer 或状态枚举函数。
   纯函数放对应组件文件并 export，测试直接 import。
2. CallCard 头部新增次要信息行渲染 details；
   卡片体条件渲染；不可展开时头部不渲染箭头且禁用 toggle 语义。
3. ReportDownloadButton 改按钮组件：状态 idle/loading/error，
   点击走现有任务提交接口发总结指令（路径A），
   成功拼 Blob 下载，失败显示错误+原始报告降级链接。
4. styles.css 新增/调整类，沿用现有 CSS 变量，不引新依赖。

## TDD 策略（红-绿-重构）
每个任务先写测试并确认失败（红），再写最小实现通过（绿），
最后重构。测试文件：
- src/callCards.test.js：buildCallDetails / isCallExpandable
- src/reportSummary.test.js：buildSummaryInput / 按钮状态机
组件渲染本身不做 DOM 测试（无测试库），靠纯函数+人工验收兜底；
这是有意识的取舍，写进 PR 说明。

## 风险与回滚
- 路径A总结任务可能出现在会话历史：实现前先验证隔离方式，
  不行则停下来汇报，不擅自改后端。
- 改动只在前端三文件+两测试文件，回滚即还原文件重新部署。

## 人工验收
- 演示站跑任务：卡片头部小字见输出上限，展开无单行大框。
- 点 AI 总结按钮：加载态→下载结构化总结，内容无编造。
- 模型报错时：错误提示+原始报告可下载。
- 窄屏（手机宽度）头部不溢出。
