# SandboxProvider Task Fork Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build task-tree-bound sandbox leases with real fork persistence/API, provider-neutral tools, canonical virtual mounts, bounded chunked writes, and layered output truncation.

**Architecture:** Root tasks own a persisted `sandbox_binding_id`; forked descendants inherit it. `ToolPolicyGateway` injects a trusted internal context after public schema validation, and MCP sandbox handlers use a lazy `SandboxLeaseManager` keyed by that binding. Local and Docker providers implement a common contract over `/mnt/user-data` and `/mnt/skills`; tools never branch on backend type.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2, Alembic, MCP Python SDK, Docker CLI, pytest.

## Global Constraints

- `/mnt/user-data` is the only writable virtual root.
- `/mnt/skills` is always read only and never defaults to personal Codex Skills.
- Root and fork descendants share one binding, workspace, provider session, and per-binding lock.
- Different bindings use different workspaces and sessions.
- Model-facing MCP schemas stay closed and cannot accept internal execution context.
- Production mutation/execution continues to require Docker and isolated task workspaces.
- Preserve the current Gateway, Ledger, Audit Outbox, Verifier, and staged rollout behavior.
- Preserve the user's untracked `docs/ai-application-engineer-interview-bank.md` in the main checkout.
- Push the completed branch as `codex/sandbox-provider`; do not merge or rewrite `main`.

---

### Task 1: Persist Task Trees and Add the Fork API

**Files:**
- Create: `alembic/versions/20260806_0007_task_sandbox_bindings.py`
- Create: `tests/test_codeagent_fork_api.py`
- Modify: `app/db/models.py`
- Modify: `app/services/persistence.py`
- Modify: `app/api/routes/code_agent.py`
- Modify: `tests/test_codeagent_agent_api.py`
- Modify: `tests/test_codeagent_control_plane_models.py`

**Interfaces:**
- Produces: `CodeAgentTask.parent_task_id: str | None` and `CodeAgentTask.sandbox_binding_id: str`.
- Produces: `create_codeagent_task(..., parent_task_id: str | None = None, sandbox_binding_id: str | None = None) -> CodeAgentTask`.
- Produces: `ForkCodeAgentTaskRequest` and `fork_codeagent_task(parent_task_id, payload, current_user, db)`.
- Produces: `POST /tasks/{parent_task_id}/fork`.

- [ ] **Step 1: Write failing persistence and API tests**

```python
def test_root_task_binds_sandbox_to_its_own_id(db, session):
    task = create_codeagent_task(db, session.id, "alice", "root")
    assert task.parent_task_id is None
    assert task.sandbox_binding_id == task.id

def test_fork_inherits_parent_security_and_binding(monkeypatch, db, parent):
    response = fork_codeagent_task(
        parent.id,
        ForkCodeAgentTaskRequest(query="child"),
        current_user=DEVELOPER,
        db=db,
    )
    child = db.get(CodeAgentTask, response["task"]["task_id"])
    assert child.parent_task_id == parent.id
    assert child.sandbox_binding_id == parent.sandbox_binding_id
    assert child.session_id == parent.session_id
    assert child.tenant_id == parent.tenant_id
    assert child.permission_tags == parent.permission_tags
```

Add separate tests for cross-owner/tenant requests, tag mismatch, deleted parents, forbidden agents, route registration, enqueue failure, and serializer output.

- [ ] **Step 2: Run RED tests**

Run: `python -m pytest tests/test_codeagent_fork_api.py tests/test_codeagent_agent_api.py tests/test_codeagent_control_plane_models.py -q`

Expected: collection/import or assertion failures because the task fields, request model, route, and persistence arguments do not exist.

- [ ] **Step 3: Implement model, migration, persistence, and API**

Use a self foreign key with `ON DELETE SET NULL`, indexed binding, and a two-stage migration backfill:

```python
parent_task_id: Mapped[str | None] = mapped_column(
    String(36), ForeignKey("codeagent_tasks.id", ondelete="SET NULL"), nullable=True, index=True
)
sandbox_binding_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
```

For root creation, flush to materialize `task.id`, set `sandbox_binding_id = task.id`, then commit. Fork creation must receive the parent's persisted binding and must not accept a client binding.

- [ ] **Step 4: Run GREEN tests and migration syntax check**

Run: `python -m pytest tests/test_codeagent_fork_api.py tests/test_codeagent_agent_api.py tests/test_codeagent_control_plane_models.py -q`

Run: `python -m compileall alembic/versions/20260806_0007_task_sandbox_bindings.py app/db/models.py app/services/persistence.py app/api/routes/code_agent.py`

Expected: all selected tests pass and compileall exits 0.

- [ ] **Step 5: Commit task-tree persistence**

```powershell
git add alembic/versions/20260806_0007_task_sandbox_bindings.py app/db/models.py app/services/persistence.py app/api/routes/code_agent.py tests/test_codeagent_fork_api.py tests/test_codeagent_agent_api.py tests/test_codeagent_control_plane_models.py
git commit -m "feat: persist sandbox task trees"
```

---

### Task 2: Centralize Virtual Mounts and Binding Workspaces

**Files:**
- Create: `app/services/codeagent_sandbox_paths.py`
- Create: `tests/test_codeagent_sandbox_paths.py`
- Modify: `app/services/codeagent_workspace.py`
- Modify: `.gitignore`

**Interfaces:**
- Produces: `SandboxMount(virtual_root: PurePosixPath, host_root: Path, writable: bool)`.
- Produces: `SandboxResolvedPath(virtual_path: PurePosixPath, host_path: Path, writable: bool)`.
- Produces: `SandboxMountTable.resolve(path, *, for_write=False, must_exist=True) -> SandboxResolvedPath`.
- Produces: `SandboxWorkspaceAllocator.acquire(binding_id: str) -> Path`.

- [ ] **Step 1: Write failing mount and allocator tests**

```python
def test_relative_paths_map_to_user_data(tmp_path):
    table = mount_table(tmp_path)
    resolved = table.resolve("app/main.py")
    assert resolved.virtual_path.as_posix() == "/mnt/user-data/app/main.py"

def test_skills_mount_is_read_only(tmp_path):
    table = mount_table(tmp_path)
    with pytest.raises(WorkspaceViolation, match="read only"):
        table.resolve("/mnt/skills/SKILL.md", for_write=True)

def test_distinct_bindings_receive_distinct_snapshots(tmp_path):
    allocator = SandboxWorkspaceAllocator(source_root=source_repo, pool_root=tmp_path / "pool")
    assert allocator.acquire("a") != allocator.acquire("b")
```

Cover absolute host paths, UNC, drive letters, NUL, `..`, reserved names, trailing dot/space, symlink/junction traversal, sensitive files, stable reacquire, excluded caches/secrets, and baseline Git initialization.

- [ ] **Step 2: Run RED tests**

Run: `python -m pytest tests/test_codeagent_sandbox_paths.py tests/test_codeagent_workspace_security.py -q`

Expected: import failures because mount and allocator types are absent.

- [ ] **Step 3: Implement the mount table and workspace allocator**

Keep TOCTOU-safe host file opening inside `WorkspaceBoundary`, but expose it only through the mount table. Create binding directories under the configured pool, copy only safe project entries, exclude `.git`, environment files, caches, venvs, `node_modules`, build outputs, and nested pool directories, then create a local Git baseline using fixed argv.

The allocator must write a binding marker atomically and reject a pre-existing directory whose marker does not match the requested binding.

- [ ] **Step 4: Run GREEN tests**

Run: `python -m pytest tests/test_codeagent_sandbox_paths.py tests/test_codeagent_workspace_security.py -q`

Expected: all selected tests pass.

- [ ] **Step 5: Commit canonical paths**

```powershell
git add .gitignore app/services/codeagent_workspace.py app/services/codeagent_sandbox_paths.py tests/test_codeagent_sandbox_paths.py
git commit -m "feat: add sandbox virtual mount table"
```

---

### Task 3: Define the Provider Contract and Layered Truncation

**Files:**
- Modify: `app/services/codeagent_sandbox.py`
- Create: `tests/test_codeagent_sandbox_provider_contract.py`

**Interfaces:**
- Produces: `SandboxExecutionContext`, `SandboxAcquireSpec`, `SandboxCommand`, `SandboxSession`, `SandboxFileRead`, `SandboxFileWrite`, and `SandboxProvider`.
- Produces: `truncate_command_output(stdout, stderr, max_bytes) -> SandboxOutput`.
- Produces: `read_file_head(...)` metadata with `next_line_start`.

- [ ] **Step 1: Write failing provider and truncation tests**

```python
def test_command_output_truncates_middle_and_preserves_tail():
    output = truncate_command_output("HEAD" + "x" * 1000 + "TAIL", "", 128)
    assert output.truncated is True
    assert output.mode == "middle"
    assert "HEAD" in output.stdout
    assert "TAIL" in output.stdout

def test_provider_protocol_does_not_expose_backend_mode_branching():
    assert isinstance(FakeProvider(), SandboxProvider)
```

Cover exact boundary sizes, UTF-8 splits, stdout/stderr budgeting, hashes, original byte counts, file head truncation, and continuation line calculation.

- [ ] **Step 2: Run RED tests**

Run: `python -m pytest tests/test_codeagent_sandbox_provider_contract.py -q`

Expected: failures because the provider types and new truncation functions do not exist.

- [ ] **Step 3: Replace the concrete backend with provider-neutral contracts**

Keep `SandboxResult.to_dict()` and `succeeded` compatibility while adding:

```python
@runtime_checkable
class SandboxProvider(Protocol):
    name: str
    def acquire(self, spec: SandboxAcquireSpec) -> SandboxSession: ...
    def execute(self, session: SandboxSession, command: SandboxCommand) -> SandboxResult: ...
    def read_file(self, session, path, max_bytes): ...
    def write_file(self, session, path, content): ...
    def release(self, session: SandboxSession) -> None: ...
```

Use byte-aware deterministic helpers; never slice encoded UTF-8 into invalid text without replacement handling.

- [ ] **Step 4: Run GREEN tests**

Run: `python -m pytest tests/test_codeagent_sandbox_provider_contract.py -q`

Expected: all provider-contract and truncation tests pass.

- [ ] **Step 5: Commit the provider contract**

```powershell
git add app/services/codeagent_sandbox.py tests/test_codeagent_sandbox_provider_contract.py
git commit -m "refactor: define sandbox provider contract"
```

---

### Task 4: Implement Local/Docker Providers and Chunked Atomic Writes

**Files:**
- Create: `app/services/codeagent_sandbox_transfer.py`
- Create: `app/services/codeagent_sandbox_providers.py`
- Create: `tests/test_codeagent_sandbox_transfer.py`
- Create: `tests/test_codeagent_sandbox_providers.py`
- Modify: `Dockerfile.sandbox`

**Interfaces:**
- Produces: `Base64ChunkWriter.write(session, path, content) -> SandboxFileWrite`.
- Produces: `LocalSandboxProvider` and `DockerSandboxProvider`.
- Produces: `create_sandbox_provider(settings, mounts, allocator) -> SandboxProvider`.

- [ ] **Step 1: Write failing chunk writer and provider tests**

```python
def test_chunk_writer_bounds_every_argv_and_uses_busybox_decode():
    writer.write(session, target, b"a" * 50000)
    assert len(transport.calls) > 3
    assert all(max(map(len, argv)) < 4000 for argv in transport.calls)
    assert any("base64 -d" in " ".join(argv) for argv in transport.calls)
    assert all("--decode" not in " ".join(argv) for argv in transport.calls)

def test_failed_chunk_keeps_original_file():
    transport.fail_on_chunk = 2
    with pytest.raises(SandboxTransportError):
        writer.write(session, target, b"replacement")
    assert provider.read_file(session, target, 100).content == b"original"
```

Also assert Docker create/start/exec reuse, security flags, `/mnt/user-data` rw, `/mnt/skills` ro, label validation, sanitized env, timeout cleanup, local hidden-window behavior, and unknown backend failure.

- [ ] **Step 2: Run RED tests**

Run: `python -m pytest tests/test_codeagent_sandbox_transfer.py tests/test_codeagent_sandbox_providers.py -q`

Expected: import failures because provider implementations are absent.

- [ ] **Step 3: Implement provider transports**

Docker must create a persistent stopped/running container without `--rm`, label it with binding identity, and run fixed commands with `docker exec`. File writing uses a same-directory temporary file and these BusyBox-compatible operations:

```text
mkdir -p
base64 -d
wc -c
sha256sum
mv -f
rm -f
```

Pass base64 and resolved paths as positional parameters to a fixed internal `sh -c` program; never interpolate model text into the program. Local writes use safe descriptors and `os.replace` with the same digest and failure semantics.

- [ ] **Step 4: Run GREEN tests and existing sandbox tests**

Run: `python -m pytest tests/test_codeagent_sandbox_transfer.py tests/test_codeagent_sandbox_providers.py tests/test_codeagent_sandbox_tools.py -q`

Expected: all selected tests pass after compatibility fixtures are updated to the provider API.

- [ ] **Step 5: Commit providers and transport**

```powershell
git add Dockerfile.sandbox app/services/codeagent_sandbox_transfer.py app/services/codeagent_sandbox_providers.py tests/test_codeagent_sandbox_transfer.py tests/test_codeagent_sandbox_providers.py tests/test_codeagent_sandbox_tools.py
git commit -m "feat: add reusable sandbox providers"
```

---

### Task 5: Add Lazy Binding Leases and Thread-Safe Reuse

**Files:**
- Modify: `app/services/codeagent_sandbox.py`
- Create: `tests/test_codeagent_sandbox_leases.py`

**Interfaces:**
- Produces: `SandboxLeaseManager.acquire(context) -> SandboxLease`.
- Produces: `SandboxLease.execute/read_file/write_file`.
- Produces: `SandboxLeaseManager.release_idle(now=None) -> int` and `close()`.

- [ ] **Step 1: Write failing lease lifecycle and concurrency tests**

```python
def test_manager_is_lazy_and_reuses_parent_binding():
    manager = SandboxLeaseManager(provider=fake, spec_factory=spec_factory, idle_ttl_seconds=300)
    assert fake.acquire_count == 0
    with manager.acquire(parent_context) as parent:
        parent.write_file(path, b"shared")
    with manager.acquire(child_context) as child:
        assert child.read_file(path, 100).content == b"shared"
    assert fake.acquire_count == 1

def test_concurrent_first_acquire_creates_one_session():
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: use_binding(manager, context), range(8)))
    assert fake.acquire_count == 1
```

Also cover different-binding isolation, per-binding serialization, cross-binding parallelism, failed acquire not cached, idle release preserving workspace, failed release eviction, and `close()`.

- [ ] **Step 2: Run RED tests**

Run: `python -m pytest tests/test_codeagent_sandbox_leases.py -q`

Expected: failures because lease manager/facade do not exist.

- [ ] **Step 3: Implement the registry, locks, and reaper**

Publish session state only after successful provider acquire. Use a registry lock only for state transitions and a separate `threading.RLock` per binding for tool calls. The daemon reaper calls `release_idle`; `close()` stops and joins it with a bounded timeout.

- [ ] **Step 4: Run GREEN tests**

Run: `python -m pytest tests/test_codeagent_sandbox_leases.py -q`

Expected: all lifecycle and concurrency tests pass without timing flakes.

- [ ] **Step 5: Commit lease management**

```powershell
git add app/services/codeagent_sandbox.py tests/test_codeagent_sandbox_leases.py
git commit -m "feat: bind lazy sandbox leases to task trees"
```

---

### Task 6: Propagate Trusted Context and Refactor Sandbox Tools

**Files:**
- Modify: `app/services/codeagent_tool_gateway.py`
- Modify: `app/services/codeagent_mcp_tools.py`
- Modify: `app/mcp/codeagent_server.py`
- Modify: `app/services/codeagent_sandbox_tools.py`
- Modify: `app/services/codeagent_agent_runtime.py`
- Modify: `tests/test_codeagent_tool_gateway.py`
- Modify: `tests/test_codeagent_mcp_tools.py`
- Modify: `tests/test_codeagent_mcp_service.py`
- Modify: `tests/test_codeagent_sandbox_tools.py`
- Modify: `tests/test_codeagent_dynamic_loop.py`

**Interfaces:**
- Produces: reserved `__codeagent_execution_context` injected only after schema validation.
- Produces: `execute_sandbox_tool(tool_name, payload, context) -> dict[str, object]`.
- Produces: `SandboxToolExecutor.execute(tool_name, payload, context) -> dict[str, object]`.

- [ ] **Step 1: Write failing context and tool tests**

```python
def test_gateway_injects_binding_from_persisted_task_not_request_context(db, task):
    gateway.execute(tool_request_for(task.id))
    internal = mcp.calls[0][1]["__codeagent_execution_context"]
    assert internal["sandbox_binding_id"] == task.sandbox_binding_id

def test_mcp_strips_internal_context_from_public_result():
    result = execute_mcp_tool("read_file", internal_payload)
    assert "__codeagent_execution_context" not in result.payload
    assert "__codeagent_execution_context" not in str(result.result)

def test_read_file_reports_head_continuation(executor, context):
    result = executor.execute("read_file", {"file_path": "/mnt/user-data/large.txt"}, context)
    assert result["content_truncated"] is True
    assert result["truncation_mode"] == "head"
    assert result["next_line_start"] > result["line_start"]
```

Cover missing/invalid context, spoofed model arguments, non-sandbox tools, parent/child lease reuse, skills reads, skills writes blocked, apply_patch chunk write, git diff, test/build, and middle truncation projection.

- [ ] **Step 2: Run RED tests**

Run: `python -m pytest tests/test_codeagent_tool_gateway.py tests/test_codeagent_mcp_tools.py tests/test_codeagent_mcp_service.py tests/test_codeagent_sandbox_tools.py tests/test_codeagent_dynamic_loop.py -q`

Expected: failures because internal context and lease-based executor APIs do not exist.

- [ ] **Step 3: Implement trusted context extraction and provider-neutral tools**

Gateway loads `CodeAgentTask` by ledger task/tenant, builds the reserved context, and adds it only to execution arguments sent to MCP. MCP extracts and validates it before normal dispatch, removes it from public payload, and supplies the typed context only to sandbox handlers.

Remove all `backend.mode`, `readonly_backend`, and direct `WorkspaceBoundary` branches from `SandboxToolExecutor`. Provider capabilities select Python/npm executable names.

- [ ] **Step 4: Run GREEN tests and governance regression**

Run: `python -m pytest tests/test_codeagent_tool_gateway.py tests/test_codeagent_mcp_tools.py tests/test_codeagent_mcp_service.py tests/test_codeagent_sandbox_tools.py tests/test_codeagent_dynamic_loop.py tests/test_codeagent_verifier.py tests/test_codeagent_tool_sequence_policy.py -q`

Expected: all selected tests pass and internal context is absent from public observations.

- [ ] **Step 5: Commit tool integration**

```powershell
git add app/services/codeagent_tool_gateway.py app/services/codeagent_mcp_tools.py app/mcp/codeagent_server.py app/services/codeagent_sandbox_tools.py app/services/codeagent_agent_runtime.py tests/test_codeagent_tool_gateway.py tests/test_codeagent_mcp_tools.py tests/test_codeagent_mcp_service.py tests/test_codeagent_sandbox_tools.py tests/test_codeagent_dynamic_loop.py
git commit -m "feat: route sandbox tools through task leases"
```

---

### Task 7: Wire Configuration, Documentation, Full Verification, and Push

**Files:**
- Modify: `app/core/config.py`
- Modify: `.env.example`
- Modify: `.env.production.example`
- Modify: `docker-compose.yml`
- Modify: `docker-compose.dev.yml`
- Modify: `README.md`
- Modify: `docs/codeagent-architecture.md`
- Modify: `docs/runbook.md`
- Create: `tests/test_codeagent_sandbox_docker_integration.py`
- Modify: `tests/test_config_safety.py`
- Modify: `tests/test_codeagent_sandbox_tools.py`

**Interfaces:**
- Produces: `codeagent_sandbox_idle_ttl_seconds`, `codeagent_sandbox_transfer_chunk_bytes`, `codeagent_sandbox_skills_root`, and `codeagent_sandbox_workspace_pool_root` settings.

- [ ] **Step 1: Write failing config and artifact tests**

```python
def test_sandbox_provider_settings_have_safe_defaults():
    settings = Settings()
    assert settings.codeagent_sandbox_idle_ttl_seconds == 300
    assert settings.codeagent_sandbox_transfer_chunk_bytes == 16384
    assert settings.codeagent_sandbox_skills_root == ""
    assert settings.codeagent_sandbox_workspace_pool_root == ".codeagent-sandboxes"
```

Extend artifact assertions for environment propagation, canonical mount docs, Docker requirements, and pool ignore rules.

- [ ] **Step 2: Run RED tests**

Run: `python -m pytest tests/test_config_safety.py tests/test_codeagent_sandbox_tools.py -q`

Expected: failures because settings and documentation wiring are missing.

- [ ] **Step 3: Implement settings and update operational artifacts**

Add Pydantic bounds: idle TTL 1-86400 seconds and transfer chunks 1024-49152 bytes. Validate configured skills/pool paths without exposing secrets. Update Compose environments, examples, README architecture, and runbook diagnostics/recovery.

- [ ] **Step 4: Run focused and full verification**

Run: `python -m pytest tests/test_config_safety.py tests/test_codeagent_sandbox_tools.py -q`

Run: `python -m pytest -q`

Run: `git diff --check`

Run: `python -m alembic heads`

Expected: all tests pass, no whitespace errors, and exactly one Alembic head `20260806_0007`.

- [ ] **Step 5: Run real Docker verification when Docker is available**

Run: `docker version --format '{{.Server.Version}}'`

If available:

```powershell
docker build -f Dockerfile.sandbox -t codeagent-sandbox:test .
python -m pytest tests/test_codeagent_sandbox_docker_integration.py -q
```

The integration test must prove one container is reused for parent/child binding, `/mnt/user-data` writes persist, `/mnt/skills` rejects writes, a test command runs, and release removes the container while preserving the binding workspace.

If Docker is unavailable, record the exact command/error and report Docker integration as unverified.

- [ ] **Step 6: Commit docs/config and final test adjustments**

```powershell
git add app/core/config.py .env.example .env.production.example docker-compose.yml docker-compose.dev.yml README.md docs/codeagent-architecture.md docs/runbook.md tests/test_config_safety.py tests/test_codeagent_sandbox_tools.py tests/test_codeagent_sandbox_docker_integration.py
git commit -m "docs: document task-bound sandbox providers"
```

- [ ] **Step 7: Verify branch contents and push**

Run: `git status --short`

Run: `git log --oneline --decorate origin/main..HEAD`

Run: `git diff --stat origin/main...HEAD`

Run: `git push -u origin codex/sandbox-provider`

Expected: clean worktree before push and remote branch updated to local HEAD.
