# CodeAgent 只读数据库边界 Runbook

## 目标与边界

`validate_readonly_sql()` 使用 SQLGlot 的 PostgreSQL 方言解析单条 SELECT，按查询作用域检查表列策略，并限制最外层 LIMIT。字段来源不明确或包含不支持的 SQL 结构时会拒绝执行。未限定 schema 的表名固定解析到 `public`，其他 schema 的表在查询和策略中都要写成 `schema.table`。

生产环境必须同时具备三层约束：

1. `READONLY_DATABASE_URL` 使用独立 PostgreSQL 角色，不能复用 API/Worker 的业务写账号。
2. 该角色只有目标 schema/table 的 `CONNECT`、`USAGE` 和 `SELECT` 权限，不拥有表、schema 或数据库，也没有 `CREATE`、`TEMP`、DML/DDL 等权限。
3. 应用在每次执行前先发出 `SET TRANSACTION READ ONLY`，再设置本事务 `statement_timeout`。

各环境的 `READONLY_DATABASE_URL` 都只接受 PostgreSQL DSN。

## 创建专用只读角色

下面命令由数据库管理员在维护窗口执行。示例变量必须替换为密钥管理系统生成的值，不要把真实密码写入仓库、工单或终端历史。

```sql
CREATE ROLE codeagent_readonly
  LOGIN
  PASSWORD :'readonly_password'
  NOSUPERUSER
  NOCREATEDB
  NOCREATEROLE
  NOINHERIT
  NOREPLICATION;

GRANT CONNECT ON DATABASE codeagent TO codeagent_readonly;
REVOKE CREATE, TEMPORARY ON DATABASE codeagent FROM codeagent_readonly;
```

连接到目标数据库后继续执行：

```sql
GRANT USAGE ON SCHEMA public TO codeagent_readonly;
REVOKE CREATE ON SCHEMA public FROM codeagent_readonly;

GRANT SELECT ON ALL TABLES IN SCHEMA public TO codeagent_readonly;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
  ON ALL TABLES IN SCHEMA public
  FROM codeagent_readonly;

ALTER DEFAULT PRIVILEGES FOR ROLE codeagent IN SCHEMA public
  GRANT SELECT ON TABLES TO codeagent_readonly;

ALTER ROLE codeagent_readonly IN DATABASE codeagent
  SET default_transaction_read_only = on;
ALTER ROLE codeagent_readonly IN DATABASE codeagent
  SET statement_timeout = '5s';
```

`ALTER DEFAULT PRIVILEGES FOR ROLE codeagent` 中的 `codeagent` 必须替换为实际创建业务表的 owner。若有多个 schema 或 owner，需要逐一授权。不要把只读角色设为表 owner，也不要授予任何写角色给它。

## 应用配置

生产密钥系统提供独立 DSN：

```env
READONLY_DATABASE_URL=postgresql+psycopg://codeagent_readonly:<secret-from-vault>@postgres:5432/codeagent
READONLY_SQL_TIMEOUT_SECONDS=5
READONLY_SQL_MAX_ROWS=100
```

启动时 `Settings.validate_production_safety()` 会拒绝以下配置：

- 未配置 `READONLY_DATABASE_URL`；
- 使用非 PostgreSQL DSN；
- 只读 DSN 复用主业务 DSN 的数据库账号。

## 上线前验收

先确认当前角色和默认只读属性：

```powershell
$env:PGPASSWORD = '<secret-from-vault>'
psql -h postgres -U codeagent_readonly -d codeagent -v ON_ERROR_STOP=1 -c "SELECT current_user; SHOW default_transaction_read_only;"
```

验证只读查询成功：

```powershell
psql -h postgres -U codeagent_readonly -d codeagent -v ON_ERROR_STOP=1 -c "BEGIN READ ONLY; SELECT 1; COMMIT;"
```

以下命令必须失败；失败才表示物理权限边界生效：

```powershell
psql -h postgres -U codeagent_readonly -d codeagent -v ON_ERROR_STOP=1 -c "UPDATE codeagent_tasks SET topic = topic WHERE false;"
psql -h postgres -U codeagent_readonly -d codeagent -v ON_ERROR_STOP=1 -c "CREATE TABLE readonly_boundary_probe(id integer);"
psql -h postgres -U codeagent_readonly -d codeagent -v ON_ERROR_STOP=1 -c "CREATE TEMP TABLE readonly_temp_probe(id integer);"
```

最后通过受控 CodeAgent SQL 接口执行一条白名单 `SELECT`，确认审计日志包含调用结论但不包含凭证。不要为了让 Agent 查询成功而临时授予写权限。

## 轮换与故障处理

- 密码轮换：在密钥系统更新 DSN，滚动重启 API/Worker，再撤销旧密码。
- 查询超时：先检查执行计划和 `READONLY_SQL_TIMEOUT_SECONDS`，不得关闭只读事务或授予写权限绕过。
- 权限不足：由 DBA 审核并只增加必要表的 `SELECT`；禁止使用 `GRANT ALL`。
- 疑似越权：立即禁用 `readonly_sql_query`、撤销角色登录权限并保留 ToolCallLedger/AuditOutbox 证据，完成审计后再恢复。
