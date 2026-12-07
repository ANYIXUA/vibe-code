"""Trusted task binding resolution for repository MCP calls."""
from __future__ import annotations

from app.core.runtime import get_runtime
from app.db.models import CodeAgentTask
from app.services.model_governance import current_model_context, model_call_context

REPOSITORY_TOOLS = frozenset({"view_source_code", "grep_search_pattern", "list_repository_files"})
SERVICE_REPOSITORY_TOOLS = frozenset({
    "search_code", "search_knowledge_base", "knowledge_search", "code_symbol_search",
    "call_graph_query", "api_doc_search", "coding_standard_search", "deepresearch_retrieval",
})


def authorized_binding(db, task):
    from app.services.codeagent_repository_binding import get_task_repository_binding
    from app.services.codeagent_repository_snapshot import RepositorySnapshotError, check_repository_access
    if not get_runtime().settings.codeagent_repository_reading_enabled:
        raise RepositorySnapshotError("repository_disabled", "Repository reading is disabled.")
    binding = get_task_repository_binding(db, task_id=task.id, tenant_id=task.tenant_id,
                                          username=task.requested_by)
    if binding is None:
        raise RepositorySnapshotError("repository_binding_invalid", "Repository binding is unavailable.")
    check_repository_access(binding.repository_url, binding.tenant_id, binding.user_id,
                            resolved_commit=binding.resolved_commit)
    return binding


def execute_bound_read(name, arguments, internal_context):
    with model_call_context(deadline_seconds=60):
        return _execute_bound_read(name, arguments, internal_context)


def _execute_bound_read(name, arguments, internal_context):
    from app.services.codeagent_repository_binding import pin_repository_commit
    from app.services.codeagent_repository_snapshot import (
        RepositorySnapshotError, resolve_default_commit, prepare_snapshot,
    )
    from app.services.codeagent_repository_reader import read_repository_tool
    context = current_model_context()
    binding = None
    try:
        if (not isinstance(internal_context, dict) or set(internal_context) != {"binding_id"}
                or internal_context["binding_id"] != context.task_id
                or not context.tenant_id or not context.tool_call_id):
            raise RepositorySnapshotError("repository_binding_invalid", "Trusted repository context is required.")
        with get_runtime().session_factory() as db:
            task = db.get(CodeAgentTask, context.task_id)
            if (task is None or task.tenant_id != context.tenant_id or not task.repository_reading
                    or task.execution_claim_id != context.execution_claim_id):
                raise RepositorySnapshotError("repository_binding_invalid", "Task repository binding is unavailable.")
            binding = authorized_binding(db, task)
            commit = binding.resolved_commit
            if not commit:
                commit = resolve_default_commit(binding.repository_url, binding.tenant_id, binding.user_id)
                commit = pin_repository_commit(db, task_id=task.id, tenant_id=task.tenant_id,
                                               username=task.requested_by, commit_sha=commit)
                db.commit()
            root = prepare_snapshot(binding.repository_url, commit, binding.tenant_id, binding.user_id)
            continuation = getattr(binding, "continuation", None)
            if continuation:
                if (continuation.get("repository_id") != binding.repository_id
                        or continuation.get("resolved_commit") != commit):
                    raise RepositorySnapshotError("repository_file_changed",
                        "仓库或提交已经改变，请选择要继续读取的文件版本。")
                if name == "view_source_code":
                    if arguments.get("file_path") != continuation.get("file_path"):
                        raise RepositorySnapshotError("repository_file_changed", "请确认需要继续读取的文件。")
                    arguments = {**arguments,
                        "expected_content_sha256": continuation.get("content_sha256")}
                    arguments.setdefault("line_start", continuation.get("next_line_start", 1))
            result = read_repository_tool(name, arguments, root=root, repository_id=binding.repository_id,
                                          resolved_commit=commit, deadline_monotonic=context.deadline)
            authorized_binding(db, task)
            return {**result, "repository_url": binding.repository_url}
    except RepositorySnapshotError as exc:
        return {"status": "failed", "error_code": exc.code, "summary": str(exc),
                **({"repository_id": binding.repository_id, "repository_url": binding.repository_url,
                    "saved_notice": binding.saved_notice} if binding else {})}
    except Exception:
        return {"status": "failed", "error_code": "repository_unavailable",
                "summary": "Repository reading failed. Retry after checking the binding and snapshot configuration."}
