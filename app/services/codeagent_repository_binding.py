"""Repository selection at authenticated task admission, before outbox commit."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import re
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.errors import ApiError, ErrorCode
from app.db.models import (
    ChatSession, CodeAgentRepositoryBinding, CodeAgentRepositoryOperation, CodeAgentRepositorySetting,
    CodeAgentTask, CodeAgentToolCall, UserAccount,
)
from app.services.codeagent_repository_snapshot import RepositorySnapshotError, normalize_repository_url


URL = re.compile(r"(?:[a-z][a-z0-9+.-]*://|git@)[^\s，。；、<>“”\"']+", re.I)
PROJECT = r"(?:我的|当前|本)?(?:项目(?:的)?(?:仓库)?|仓库)(?:地址)?"
SET = re.compile(
    rf"^(?:请)?(?:{PROJECT}\s*(?:是|为|设为|设置为|更新为|改为|[:：])|"
    rf"(?:将|把)?{PROJECT}\s*(?:设置|设|更新|改|切换)(?:为|成|到)|"
    rf"(?:设置|更新|记住|保存|切换){PROJECT}\s*(?:为|是|[:：])?|"
    rf"(?:把|将)\s*\S+\s*(?:设为|设置为|作为){PROJECT}|"
    r"(?:my|the current) (?:project )?(?:repository|repo)(?: url)? is\b|"
    r"(?:set|update|change|remember) my (?:project )?(?:repository|repo)(?: url)?\b)", re.I)
CLEAR = re.compile(rf"^(?:请)?(?:忘记|清除|删除|清空){PROJECT}$|^(?:forget|clear) my (?:project )?(?:repo|repository)(?: url)?$", re.I)
QUERY = re.compile(rf"^(?:当前记住的是哪个仓库|{PROJECT}(?:是(?:什么|哪个|哪一个)|是多少)|"
                   rf"(?:查询|查看|显示){PROJECT}|what(?:'s| is) my (?:current )?(?:project )?(?:repo|repository)(?: url)?)$", re.I)
CONTINUE = re.compile(r"^(?:请)?(?:继续(?:读|阅读|看)(?:后面|后续|剩下|下一|这个文件|该文件|下去|完|取)?|continue reading|read the next)", re.I)
READ = re.compile(r"(?:读|看|找|定位|列|浏览|搜索|解释|分析|检查|展示|打开|有哪些|目录|结构|调用链|实现|"
                  r"\bread\b|\bshow\b|\bsearch\b|\blist\b|\bexplain\b|\bfind\b|\binspect\b)", re.I)
SOURCE = re.compile(r"(?:项目|仓库|目录|代码|源码|实现|调用链|入口|文件|README\b|\brepo(?:sitory)?\b|"
                    r"\b(?:source|implementation|function|directory|files?)\b|\b[\w.-]+\.[a-z0-9]{1,8}\b)", re.I)
FILE_ONLY = re.compile(r"[\w./-]+\.[a-z0-9]{1,8}", re.I)


@dataclass(frozen=True)
class TaskRepositoryBinding:
    task_id: str
    tenant_id: str
    user_id: str
    repository_id: str
    repository_url: str
    setting_version: int
    resolved_commit: str | None
    continuation: dict | None
    saved_notice: str | None

    @property
    def binding_id(self):
        return self.task_id


@dataclass
class RepositoryAdmission:
    final_answer: str | None = None
    repository_url: str | None = None
    setting_version: int = 0
    user_id: str | None = None
    saved_notice: str | None = None
    continuation: dict | None = None
    receipt: CodeAgentRepositoryOperation | None = None
    replay: CodeAgentTask | None = None

    def attach(self, db, task):
        if self.repository_url:
            db.add(CodeAgentRepositoryBinding(
                task_id=task.id, tenant_id=task.tenant_id, user_id=self.user_id,
                repository_id=_digest(self.repository_url), repository_url=self.repository_url,
                setting_version=self.setting_version, continuation=self.continuation, saved_notice=self.saved_notice,
            ))
        if self.receipt is not None:
            self.receipt.task_id = task.id


def _digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def _intent(text):
    query = text.strip().rstrip("。？！?! ").strip()
    if CLEAR.fullmatch(query):
        return "clear", None, False
    if QUERY.fullmatch(query):
        return "query", None, False
    if SET.match(query):
        urls = URL.findall(query)
        if len(urls) > 1:
            return "ambiguous", None, False
        try:
            url = normalize_repository_url(urls[0] if urls else "")
        except RepositorySnapshotError as exc:
            raise ApiError(422, ErrorCode.VALIDATION_ERROR, str(exc)) from exc
        # The command must directly designate the supplied URL. Quoted examples or
        # conditionals after the command are insufficient to authorize a change.
        if not (re.fullmatch(r"\s*" + re.escape(urls[0]), query[SET.match(query).end():].split("，")[0].split(",")[0])
                or re.match(r"^(?:请)?(?:把|将)\s*" + re.escape(urls[0]), query)
                or re.match(r"^\s*(?:to|as)\s+" + re.escape(urls[0]), query[SET.match(query).end():], re.I)
                or query[SET.match(query).end():].lstrip().startswith(urls[0])):
            return "ambiguous", None, False
        remainder = query.split(urls[0], 1)[1]
        return "set", url, bool(READ.search(remainder))
    if CONTINUE.match(query):
        return "continue", None, True
    if URL.search(query) and re.search(r"别人说|他(?:人)?说|引用|示例|举例", query):
        return "ordinary", None, False
    if URL.search(query) and READ.search(query):
        return "explicit_url_read", None, False
    if URL.search(query) or "/mnt/" in query:
        return "ordinary", None, False
    if FILE_ONLY.fullmatch(query):
        return "read", None, True
    if SOURCE.search(query) and READ.search(query):
        explicit = bool(re.search(r"仓库|\brepo(?:sitory)?\b|readme\b|项目的", query, re.I))
        return "read" if explicit else "possible", None, True
    return "ordinary", None, False


def _current_text(setting):
    return f"当前项目仓库是 {setting.repository_url}。" if setting and setting.repository_url else "当前未设置项目仓库地址。"


def _reading_cursor(db, user, session_id, parent):
    if parent is None and session_id:
        parent = db.scalars(select(CodeAgentTask).where(
            CodeAgentTask.session_id == session_id, CodeAgentTask.tenant_id == user["tenant_id"],
            CodeAgentTask.requested_by == user["username"], CodeAgentTask.is_deleted.is_(False),
            CodeAgentTask.repository_reading.is_(True),
        ).order_by(CodeAgentTask.created_at.desc(), CodeAgentTask.id.desc()).limit(1)).first()
    if parent is None or not parent.repository_reading:
        return None
    previous = get_task_repository_binding(db, task_id=parent.id, tenant_id=user["tenant_id"], username=user["username"])
    if not previous or not previous.resolved_commit:
        return None
    result = db.scalars(select(CodeAgentToolCall.result_summary).where(
        CodeAgentToolCall.task_id == parent.id, CodeAgentToolCall.tenant_id == user["tenant_id"],
        CodeAgentToolCall.requested_by == user["username"], CodeAgentToolCall.tool_name == "view_source_code",
        CodeAgentToolCall.status == "succeeded", CodeAgentToolCall.observation_status == "succeeded",
    ).order_by(CodeAgentToolCall.updated_at.desc(), CodeAgentToolCall.id.desc()).limit(1)).first()
    if (not isinstance(result, dict) or result.get("result_truncated") or result.get("line_truncated")
            or result.get("repository_id") != previous.repository_id or result.get("resolved_commit") != previous.resolved_commit
            or not isinstance(result.get("file_path"), str) or not result["file_path"]
            or not re.fullmatch("[0-9a-f]{64}", str(result.get("content_sha256", "")))
            or type(result.get("next_line_start")) is not int or result["next_line_start"] < 1):
        return None
    return {key: result[key] for key in ("repository_id", "resolved_commit", "file_path", "content_sha256", "next_line_start")}


def admit_repository_request(db, user, payload, *, enabled, session_id=None, parent=None, attached=False):
    action, url, read = _intent(payload.query)
    if action == "ordinary" or (attached and action in {"possible", "read", "continue"}):
        return RepositoryAdmission()
    if action == "ambiguous":
        return RepositoryAdmission(final_answer="请明确指定一个 GitHub HTTPS 仓库根地址。")
    if action == "explicit_url_read":
        return RepositoryAdmission(final_answer="请明确将要读取的地址指定为当前项目仓库，例如‘我的项目仓库是 GitHub HTTPS 仓库根地址’。")
    if not enabled and action != "possible":
        return RepositoryAdmission(final_answer="仓库读取功能已停用。")
    account_stmt = select(UserAccount).where(
        UserAccount.tenant_id == user["tenant_id"], UserAccount.username == user["username"], UserAccount.is_active.is_(True))
    account = db.scalar(account_stmt)
    if not account:
        if action == "possible":
            return RepositoryAdmission()
        raise ApiError(403, ErrorCode.AUTH_FORBIDDEN, "当前账号没有仓库访问权限。")
    owner = (account.tenant_id, account.id)
    setting = db.get(CodeAgentRepositorySetting, owner, populate_existing=True)
    version = setting.version if setting else 0
    admission = RepositoryAdmission(user_id=account.id, setting_version=version)
    if action == "query":
        admission.final_answer = _current_text(setting)
        return admission
    if action in {"set", "clear"}:
        expected = payload.expected_repository_version if payload.expected_repository_version is not None else version
        # The account exists before the first setting. Its row lock serializes
        # that first insert as well as replay checks and subsequent CAS updates.
        if db.scalar(account_stmt.with_for_update().execution_options(populate_existing=True)) is None:
            raise ApiError(403, ErrorCode.AUTH_FORBIDDEN, "当前账号没有仓库访问权限。")
        setting = db.get(CodeAgentRepositorySetting, owner, populate_existing=True)
        version = setting.version if setting else 0
        key = payload.operation_id or str(uuid4())
        fingerprint = _digest(payload.query + "\0" + str(payload.expected_repository_version))
        existing = db.get(CodeAgentRepositoryOperation, (*owner, key))
        if existing:
            if existing.request_hash != fingerprint:
                raise ApiError(409, ErrorCode.TASK_STATE_CONFLICT, "操作编号已用于其他请求。")
            previous = db.get(CodeAgentTask, existing.task_id) if existing.task_id else None
            if previous and not previous.is_deleted and not previous.session.is_deleted:
                admission.replay = previous
            else:
                admission.final_answer = "此操作已处理。" + _current_text(setting)
            return admission
        if version != expected:
            raise ApiError(409, ErrorCode.TASK_STATE_CONFLICT,
                           f"项目设置已更新（版本 {version}）。" + _current_text(setting))
        if setting is None:
            setting = CodeAgentRepositorySetting(tenant_id=owner[0], user_id=owner[1], version=0)
            db.add(setting)
        if action == "clear" or setting.repository_url != url:
            setting.repository_url = url
            setting.version += 1
        admission.setting_version = setting.version
        admission.receipt = CodeAgentRepositoryOperation(tenant_id=owner[0], user_id=owner[1], operation_id=key,
                                                         request_hash=fingerprint, version=setting.version)
        db.add(admission.receipt)
        admission.saved_notice = f"项目仓库地址已保存为 {url}，尚未读取仓库。" if action == "set" else "项目仓库地址已清除。"
        if not read:
            admission.final_answer = admission.saved_notice
            return admission
    if not setting or not setting.repository_url:
        if action == "possible":
            return RepositoryAdmission()
        return RepositoryAdmission(final_answer="当前未设置项目仓库地址，请先指定 GitHub HTTPS 仓库根地址。")
    if not enabled:
        return RepositoryAdmission(final_answer="仓库读取功能已停用。")
    if action == "continue":
        cursor = _reading_cursor(db, user, session_id, parent)
        if not cursor or cursor["repository_id"] != _digest(setting.repository_url):
            return RepositoryAdmission(final_answer="请确认要继续读取的仓库版本、文件路径和起始行。")
        admission.continuation = cursor
    admission.repository_url = setting.repository_url
    return admission


def get_task_repository_binding(db: Session, *, task_id, tenant_id, username):
    row = db.execute(select(CodeAgentRepositoryBinding, UserAccount.permission_tags, CodeAgentTask.permission_tags,
                            UserAccount.role, CodeAgentTask.agent_name)
        .join(CodeAgentTask, CodeAgentTask.id == CodeAgentRepositoryBinding.task_id)
        .join(UserAccount, UserAccount.id == CodeAgentRepositoryBinding.user_id)
        .join(ChatSession, ChatSession.id == CodeAgentTask.session_id)
        .where(CodeAgentTask.id == task_id, CodeAgentTask.repository_reading.is_(True), CodeAgentTask.is_deleted.is_(False),
               CodeAgentTask.tenant_id == tenant_id, CodeAgentTask.requested_by == username,
               ChatSession.tenant_id == tenant_id, ChatSession.owner_username == username, ChatSession.is_deleted.is_(False),
               UserAccount.tenant_id == tenant_id, UserAccount.username == username, UserAccount.is_active.is_(True),
               CodeAgentRepositoryBinding.tenant_id == tenant_id).execution_options(populate_existing=True)).one_or_none()
    if not row or set(row[1] or []) != set(row[2] or []):
        return None
    from app.services.codeagent_rbac import evaluate_role_agent_access, load_rbac_policy, resolve_role_tool_access
    from app.services.opencode_agent_config import get_agent_profile
    from app.services.policy_availability import PolicyUnavailableError
    try:
        policy = load_rbac_policy()
        agent = get_agent_profile(row[4])
        if not evaluate_role_agent_access(policy, row[3], row[4]).allowed:
            return None
        if any(resolve_role_tool_access(policy, row[3], agent, tool).action != "allow"
               for tool in ("view_source_code", "grep_search_pattern", "list_repository_files")):
            return None
    except (KeyError, PolicyUnavailableError):
        return None
    binding = row[0]
    return TaskRepositoryBinding(**{k: getattr(binding, k) for k in TaskRepositoryBinding.__dataclass_fields__})


def pin_repository_commit(db: Session, *, task_id, tenant_id, username, commit_sha):
    if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise RepositorySnapshotError("repository_commit_invalid", "仓库提交编号无效。")
    binding = get_task_repository_binding(db, task_id=task_id, tenant_id=tenant_id, username=username)
    if binding is None:
        raise RepositorySnapshotError("repository_binding_invalid", "仓库绑定不可用。")
    db.execute(update(CodeAgentRepositoryBinding).where(
        CodeAgentRepositoryBinding.task_id == task_id, CodeAgentRepositoryBinding.tenant_id == tenant_id,
        CodeAgentRepositoryBinding.user_id == binding.user_id, CodeAgentRepositoryBinding.resolved_commit.is_(None),
    ).values(resolved_commit=commit_sha))
    winner = db.scalar(select(CodeAgentRepositoryBinding.resolved_commit).where(CodeAgentRepositoryBinding.task_id == task_id))
    if not winner:
        raise RepositorySnapshotError("repository_binding_invalid", "仓库绑定不可用。")
    return winner
