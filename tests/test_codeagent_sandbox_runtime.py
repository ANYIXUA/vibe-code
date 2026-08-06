from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.codeagent_sandbox import SandboxExecutionContext
from app.services.codeagent_sandbox_runtime import create_sandbox_lease_manager
from app.services.codeagent_workspace import WorkspaceViolation


def _settings(source: Path, pool: Path, skills: Path | None):
    return SimpleNamespace(
        codeagent_workspace_root=str(source),
        codeagent_sandbox_write_enabled=False,
        codeagent_sandbox_execution_enabled=False,
        codeagent_sandbox_workspace_isolated=False,
        codeagent_sandbox_workspace_pool_root=str(pool),
        codeagent_sandbox_skills_root=str(skills) if skills is not None else "",
        codeagent_sandbox_backend="local",
        codeagent_sandbox_image="codeagent-sandbox:test",
        codeagent_sandbox_container_runtime="docker",
        codeagent_sandbox_max_output_bytes=4096,
        codeagent_sandbox_memory_limit="256m",
        codeagent_sandbox_cpu_limit="0.5",
        codeagent_sandbox_pids_limit=32,
        codeagent_sandbox_user="65532:65532",
        codeagent_sandbox_transfer_chunk_bytes=1024,
        codeagent_sandbox_idle_ttl_seconds=300,
    )


def test_runtime_factory_is_lazy_and_mounts_only_explicit_approved_skills(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    skills = tmp_path / "approved-skills"
    pool = tmp_path / "pool"
    source.mkdir()
    skills.mkdir()
    (source / "app.py").write_bytes(b"VALUE = 1\n")
    (skills / "SKILL.md").write_bytes(b"# Approved\n")
    manager = create_sandbox_lease_manager(
        _settings(source, pool, skills),
        project_root=tmp_path,
    )
    context = SandboxExecutionContext(
        task_id="task-a",
        parent_task_id=None,
        sandbox_binding_id="binding-a",
        tenant_id="tenant-a",
    )

    assert list(pool.iterdir()) == []
    try:
        with manager.acquire(context) as lease:
            assert lease.read_file("/mnt/skills/SKILL.md", max_bytes=100).content == (
                b"# Approved\n"
            )
            with pytest.raises(WorkspaceViolation, match="read only"):
                lease.write_file("/mnt/skills/SKILL.md", b"changed")
        assert any(path.is_dir() for path in pool.iterdir())
    finally:
        manager.close()


def test_runtime_factory_rejects_workspace_pool_inside_skills_root(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    skills = tmp_path / "approved-skills"
    source.mkdir()
    skills.mkdir()

    with pytest.raises(RuntimeError, match="inside the skills root"):
        create_sandbox_lease_manager(
            _settings(source, skills / "pool", skills),
            project_root=tmp_path,
        )
    assert not (skills / "pool").exists()
