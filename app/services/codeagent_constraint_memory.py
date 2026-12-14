"""约束启用时的可选记忆投影。Provider 只接收可见性边界和不可变的记忆 ID。"""
from itertools import islice
from typing import Protocol


class MemoryProvider(Protocol):
    name: str

    def recall(self, *, tenant_id: str, requested_by: str, session_id: str, task_id: str,
               permission_tags: tuple[str, ...], memory_ids: tuple[str, ...] | None) -> list[dict]: ...


def recall_references(provider: MemoryProvider | None, request, ledger: dict, checkpoint: dict | None):
    """恢复只接受原快照中的 ID；身份、权限和作用域每次重新检查。"""
    saved = checkpoint or {}
    restoring = checkpoint is not None
    name = saved.get("memory_provider") if restoring else getattr(provider, "name", None)
    refs = list(saved.get("long_term_memory_refs", []))
    snapshot = {"memory_snapshot_version": 1, "memory_provider": name, "long_term_memory_refs": refs}
    if not isinstance(name, str) or not name or not provider or provider.name != name or (restoring and not refs):
        if not isinstance(name, str):
            snapshot["memory_provider"] = None
        return snapshot, [], []
    audience = dict(tenant_id=request.tenant_id, requested_by=request.requested_by,
                    session_id=request.session_id, permission_tags=request.permission_tags)
    visible = {}
    blocked = set()
    try:
        rows = provider.recall(**audience, task_id=request.task_id, memory_ids=tuple(refs) if restoring else None)
        for row in islice(rows, 32):
            if not isinstance(row, dict):
                continue
            key, text = row.get("memory_id"), row.get("text")
            tags = row.get("permission_tags")
            if (not isinstance(key, str) or not 1 <= len(key) <= 128 or key in visible
                    or (restoring and key not in refs) or not isinstance(text, str) or not text.strip()
                    or len(text) > 12000 or row.get("task_id") not in (None, request.task_id)
                    or row.get("tenant_id") != request.tenant_id or row.get("requested_by") != request.requested_by
                    or row.get("session_id") != request.session_id
                    or not isinstance(tags, (tuple, list)) or not all(isinstance(tag, str) for tag in tags)
                    or sorted(tags) != sorted(request.permission_tags)):
                continue
            # 仅接收事实。没有足够依据判断自由文本建议安全时，整条建议退出装配。
            if row.get("kind") != "fact":
                linked = row.get("constraint_ids")
                if row.get("kind") == "suggestion":
                    blocked.update(entry["constraint_id"] for entry in ledger["entries"]
                                   if (isinstance(linked, (list, tuple)) and entry["constraint_id"] in linked)
                                   or (not linked and entry["status"] == "active" and entry["hardness"] == "hard"))
                continue
            visible[key] = {"memory_id": key, "text": text}
    except Exception:
        # 可选召回故障不影响任务，禁止用新结果替换已经固定的引用。
        return snapshot, [], []
    if not restoring:
        refs.extend(visible)
    return snapshot, [visible[key] for key in refs if key in visible], sorted(blocked)
