from __future__ import annotations

from pathlib import Path

from app.services.codeagent_sandbox import (
    SandboxAcquireSpec,
    SandboxExecutionContext,
    SandboxLeaseManager,
)
from app.services.codeagent_sandbox_paths import (
    SandboxWorkspaceAllocator,
    parse_numeric_sandbox_user,
)
from app.services.codeagent_sandbox_providers import create_sandbox_provider
from app.services.codeagent_workspace import WorkspaceBoundary


# 校验源工作区隔离条件，装配快照分配器、提供方和租约管理器。
def create_sandbox_lease_manager(settings, *, project_root: Path) -> SandboxLeaseManager:
    configured_root = Path(settings.codeagent_workspace_root)
    source_root = configured_root if configured_root.is_absolute() else project_root / configured_root
    source_boundary = WorkspaceBoundary(source_root)
    mutation_enabled = (
        settings.codeagent_sandbox_write_enabled
        or settings.codeagent_sandbox_execution_enabled
    )
    if mutation_enabled:
        if not settings.codeagent_sandbox_workspace_isolated:
            raise RuntimeError("Sandbox mutation requires an isolated task workspace.")
        # 允许修改或执行时，先验证任务源是关联 worktree 且根目录无敏感条目。
        source_boundary.require_isolated_worktree()

    pool_setting = Path(settings.codeagent_sandbox_workspace_pool_root)
    pool_root = pool_setting if pool_setting.is_absolute() else project_root / pool_setting
    skills_setting = str(settings.codeagent_sandbox_skills_root or "").strip()
    if skills_setting:
        configured_skills = Path(skills_setting)
        skills_root = (
            configured_skills if configured_skills.is_absolute() else project_root / configured_skills
        )
        skills_root = WorkspaceBoundary(skills_root).root
        try:
            pool_root.relative_to(skills_root)
        except ValueError:
            pass
        else:
            raise RuntimeError("Sandbox workspace pool cannot be inside the skills root.")
    else:
        skills_root = pool_root / "_empty-skills"

    backend = str(settings.codeagent_sandbox_backend).strip().casefold()
    if backend == "docker":
        owner_uid, owner_gid = parse_numeric_sandbox_user(settings.codeagent_sandbox_user)
    else:
        owner_uid = owner_gid = None
    allocator = SandboxWorkspaceAllocator(
        source_root=source_boundary.root,
        pool_root=pool_root,
        owner_uid=owner_uid,
        owner_gid=owner_gid,
    )
    if not skills_setting:
        skills_root.mkdir(parents=True, exist_ok=True)

    provider = create_sandbox_provider(
        settings.codeagent_sandbox_backend,
        image=settings.codeagent_sandbox_image,
        container_runtime=settings.codeagent_sandbox_container_runtime,
        max_output_bytes=settings.codeagent_sandbox_max_output_bytes,
        memory_limit=settings.codeagent_sandbox_memory_limit,
        cpu_limit=settings.codeagent_sandbox_cpu_limit,
        pids_limit=settings.codeagent_sandbox_pids_limit,
        run_as_user=settings.codeagent_sandbox_user,
        transfer_chunk_bytes=settings.codeagent_sandbox_transfer_chunk_bytes,
    )
    if settings.codeagent_sandbox_execution_enabled and provider.name == "local":
        raise RuntimeError("Sandbox command execution requires an isolated provider.")

    # 按任务绑定获取工作区快照，并将调用截止时间写入会话获取规格。
    def build_spec(
        context: SandboxExecutionContext,
        deadline_monotonic: float | None,
    ) -> SandboxAcquireSpec:
        return SandboxAcquireSpec(
            context=context,
            # 同一绑定复用独立快照，快照复制与容器准备共享 MCP 的剩余时间。
            user_data_root=allocator.acquire(
                context.sandbox_binding_id,
                deadline_monotonic=deadline_monotonic,
            ),
            skills_root=skills_root,
            deadline_monotonic=deadline_monotonic,
        )

    # 为没有外层截止时间的调用构造会话获取规格。
    def spec_factory(context: SandboxExecutionContext) -> SandboxAcquireSpec:
        return build_spec(context, None)

    # 为带截止时间的调用构造共享同一预算的会话获取规格。
    def deadline_spec_factory(
        context: SandboxExecutionContext,
        deadline_monotonic: float,
    ) -> SandboxAcquireSpec:
        return build_spec(context, deadline_monotonic)

    return SandboxLeaseManager(
        provider=provider,
        spec_factory=spec_factory,
        deadline_spec_factory=deadline_spec_factory,
        idle_ttl_seconds=float(settings.codeagent_sandbox_idle_ttl_seconds),
    )
