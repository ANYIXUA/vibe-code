# CodeAgent 代码索引

代码索引用于 CodeAgent 工作流和 API 的代码索引端点。它让助手能够直接理解本地模块、函数、类、导入、API 路由和相关调用图边。

## 索引范围

- `app`：API、服务、核心配置、数据库模型、Worker 和 CLI 代码。
- `alembic`：数据库迁移定义。
- `ops`：Prometheus、Grafana、Alertmanager 和告警规则。

生成缓存、虚拟环境和编辑器元数据会被排除。

## 主要能力

- `get_code_index_summary`：返回文件、符号和路由数量的汇总信息。
- `list_api_routes`：列出检测到的 FastAPI 路由。
- `search_symbols`：根据查询搜索类、函数和路由处理器。
- `build_call_graph`：返回相关符号和引用组成的本地调用图。

## 运维说明

索引在进程内构建并缓存。部署变更或文档更新后，可以通过检索缓存清理接口刷新它。
