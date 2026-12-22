# Tasks：执行清单（按顺序，每项先红后绿）

- [ ] T1 写 callCards.test.js：buildCallDetails 三个用例
      （含输出上限 / attempt=1 不含尝试 / 时限仅 running），
      运行 npm test 确认失败（红）。
- [ ] T2 CallCards.jsx 抽 buildCallDetails 并导出，测试转绿。
- [ ] T3 写 isCallExpandable 用例（均空不可展开 / 任一非空可展开），
      确认红；实现并导出，转绿。
- [ ] T4 CallCard 头部渲染 details 次要行；卡片体条件渲染；
      不可展开时去箭头与 toggle 语义；styles.css 配套。
- [ ] T5 写 reportSummary.test.js：buildSummaryInput 用例
      （含提问与最终答复 / 不含工具日志与 token），确认红。
- [ ] T6 实现 buildSummaryInput 并导出，转绿。
- [ ] T7 写按钮状态机用例（idle→loading 禁用→success/error），
      确认红；实现状态逻辑，转绿。
- [ ] T8 App.jsx ReportDownloadButton 改 AI 总结按钮：
      路径A发总结指令、Blob 下载、失败降级原始报告；
      styles.css 按钮样式。
- [ ] T9 全量验证：npm test 全绿，npm run build 通过。
- [ ] T10 人工验收清单逐项过（见 plan.md），截图留档。

## 执行约束
- 只改 CallCards.jsx、App.jsx、styles.css，新增两个测试文件。
- 每项任务测试与实现分开提交/说明，不许先写实现再补测试。
- 路径A隔离问题验证不过时停在 T8 前汇报，不擅自改后端。
