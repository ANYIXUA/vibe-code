from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import TypeVar


T = TypeVar("T")
logger = logging.getLogger(__name__)


class PolicyUnavailableError(RuntimeError):
    """无法安全加载所需的授权控制。"""

    # 保存策略名、规范路径和不可用原因，向外提供稳定的失败类型。
    def __init__(self, policy_name: str, path: Path, reason: str) -> None:
        self.policy_name = policy_name
        self.path = path
        self.reason = reason
        super().__init__(f"Policy {policy_name!r} is unavailable.")


@dataclass(frozen=True)
class _CachedPolicy:
    fingerprint: str
    value: object
    dependency_version: str | None
    publication: object


@dataclass(frozen=True)
class _PolicyState:
    status: str
    reason: str | None
    fingerprint: str
    publication: object | None = field(default=None, compare=False)


@dataclass(frozen=True)
class _PolicySource:
    status: str
    fingerprint: str
    text: str | None = None
    error: Exception | None = None


_lock = RLock()
_cache: dict[tuple[str, Path], _CachedPolicy] = {}
_states: dict[tuple[str, Path], _PolicyState] = {}
_identity_locks: dict[tuple[str, Path], RLock] = {}
_MAX_STABLE_READ_ATTEMPTS = 32


# 规范策略名和绝对路径，构造缓存与加载锁的共同身份。
def _identity(policy_name: str, path: Path) -> tuple[str, Path]:
    return policy_name.strip(), path.expanduser().resolve(strict=False)


# 在注册表锁保护下为每个策略身份分配独立可重入锁。
def _identity_lock(identity: tuple[str, Path]) -> RLock:
    with _lock:
        return _identity_locks.setdefault(identity, RLock())


# 严格按 UTF-8 读取策略并计算内容指纹，区分缺失、不可读和无效编码。
def _read_policy_source(path: Path) -> _PolicySource:
    try:
        content = path.read_bytes()
    except FileNotFoundError as exc:
        return _PolicySource(status="missing", fingerprint="missing", error=exc)
    except OSError as exc:
        return _PolicySource(
            status="unreadable",
            fingerprint=f"unreadable:{type(exc).__name__}",
            error=exc,
        )
    fingerprint = hashlib.sha256(content).hexdigest()
    try:
        text = content.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        return _PolicySource(
            status="invalid",
            fingerprint=fingerprint,
            error=exc,
        )
    return _PolicySource(
        status="available",
        fingerprint=fingerprint,
        text=text,
    )


# 捕获策略探测中的异常，将意外读取失败收敛为不可用源状态。
def _probe_policy_source(path: Path) -> _PolicySource:
    try:
        return _read_policy_source(path)
    except Exception as exc:
        return _PolicySource(
            status="unreadable",
            fingerprint=f"probe_error:{type(exc).__name__}",
            error=exc,
        )


# 比较源状态与内容指纹，判断读取期间是否发生策略变更。
def _same_source(left: _PolicySource, right: _PolicySource) -> bool:
    return left.status == right.status and left.fingerprint == right.fingerprint


# 为测试提供发布前权威读取之前的注入点。
def _before_policy_commit(
    identity: tuple[str, Path],
    fingerprint: str,
) -> None:
    """测试注入点：在发布前的权威源读取之前执行。"""


# 为测试提供最后一次发布前读取之后的注入点。
def _after_authoritative_policy_read(
    identity: tuple[str, Path],
    fingerprint: str,
) -> None:
    """测试注入点：在最后一次发布前读取之后、发布之前执行。"""


# 为测试提供发布完成、最终验证尚未执行时的注入点。
def _after_policy_publish(
    identity: tuple[str, Path],
    fingerprint: str,
) -> None:
    """测试注入点：在发布之后、权威结果复验之前执行。"""


# 在发布前再次核验策略源指纹，拒绝将读取期间变化的内容发布为授权策略。
def _source_stable_before_publish(
    identity: tuple[str, Path],
    expected: _PolicySource,
) -> bool:
    try:
        preliminary = _probe_policy_source(identity[1])
        if not _same_source(preliminary, expected):
            return False
        _before_policy_commit(identity, expected.fingerprint)
        authoritative = _probe_policy_source(identity[1])
        if not _same_source(authoritative, expected):
            return False
        _after_authoritative_policy_read(identity, expected.fingerprint)
    except Exception:
        return False
    return True


# 清除同名策略旧路径的就绪状态，避免路径切换后保留陈旧结论。
def _drop_other_policy_states(identity: tuple[str, Path]) -> None:
    for other in [key for key in _states if key[0] == identity[0] and key != identity]:
        _states.pop(other, None)


# 记录结构化策略不可用告警，保留策略名和失败原因。
def _warn_policy_unavailable(identity: tuple[str, Path], reason: str, event: str) -> None:
    logger.warning(
        event,
        extra={
            "event": event,
            "component": "policy",
            "error_code": "POLICY_UNAVAILABLE",
            "metadata": {"policy_name": identity[0], "reason": reason},
        },
    )


# 读取依赖版本并隔离加载异常，使依赖失败进入策略不可用流程。
def _dependency_version(
    loader: Callable[[], str] | None,
) -> tuple[str | None, Exception | None]:
    if loader is None:
        return None, None
    try:
        return loader(), None
    except Exception as exc:
        return None, exc


# 验证依赖仍可读取且版本未变，防止发布绑定陈旧依赖的策略。
def _dependency_matches(loader: Callable[[], str] | None, expected: str | None) -> bool:
    current, error = _dependency_version(loader)
    return error is None and current == expected


# 按发布令牌撤销本次缓存及状态，避免覆盖其他已更新的发布。
def _rollback_publication(
    identity: tuple[str, Path],
    publication: object,
    observed: _PolicySource,
) -> None:
    with _lock:
        cached = _cache.get(identity)
        if cached is not None and cached.publication is publication:
            _cache.pop(identity, None)
        state = _states.get(identity)
        if state is not None and state.publication is publication:
            _states[identity] = _PolicyState(
                status="unavailable",
                reason="unstable",
                fingerprint=f"unstable:{observed.fingerprint}",
            )


# 确认源及依赖的失败状态稳定后发布不可用状态，并清除旧授权缓存。
def _publish_unavailable_if_stable(
    identity: tuple[str, Path],
    source: _PolicySource,
    *,
    reason: str,
    event: str,
    dependency_loader: Callable[[], str] | None = None,
    dependency_must_be_unavailable: bool = False,
) -> bool:
    if not _source_stable_before_publish(identity, source):
        return False
    publication = object()
    state = _PolicyState(
        status="unavailable",
        reason=reason,
        fingerprint=source.fingerprint,
        publication=publication,
    )
    with _lock:
        previous = _states.get(identity)
        _drop_other_policy_states(identity)
        _states[identity] = state
        _cache.pop(identity, None)

    try:
        _after_policy_publish(identity, source.fingerprint)
    except Exception as exc:
        observed = _PolicySource(
            status="unreadable",
            fingerprint=f"publication_probe_error:{type(exc).__name__}",
            error=exc,
        )
        _rollback_publication(identity, publication, observed)
        return False
    observed = _probe_policy_source(identity[1])
    _dependency_value, dependency_error = _dependency_version(dependency_loader)
    dependency_stable = (
        dependency_error is not None
        if dependency_must_be_unavailable
        else dependency_loader is None
    )
    if not _same_source(observed, source) or not dependency_stable:
        _rollback_publication(identity, publication, observed)
        return False
    if previous != state:
        _warn_policy_unavailable(identity, reason, event)
    return True


# 在发布前后核验源与依赖版本，只有稳定内容才能进入可用授权缓存。
def _publish_available_if_stable(
    identity: tuple[str, Path],
    source: _PolicySource,
    value: object,
    *,
    dependency_version: str | None,
    dependency_loader: Callable[[], str] | None,
) -> bool:
    if not _source_stable_before_publish(identity, source):
        return False
    if not _dependency_matches(dependency_loader, dependency_version):
        return False
    publication = object()
    with _lock:
        _cache[identity] = _CachedPolicy(
            fingerprint=source.fingerprint,
            value=value,
            dependency_version=dependency_version,
            publication=publication,
        )
        _drop_other_policy_states(identity)
        _states[identity] = _PolicyState(
            status="available",
            reason=None,
            fingerprint=source.fingerprint,
            publication=publication,
        )

    try:
        _after_policy_publish(identity, source.fingerprint)
    except Exception as exc:
        observed = _PolicySource(
            status="unreadable",
            fingerprint=f"publication_probe_error:{type(exc).__name__}",
            error=exc,
        )
        _rollback_publication(identity, publication, observed)
        return False
    # 发布后再读一次源与依赖，若发生变化则仅撤销本次发布令牌对应的缓存。
    observed = _probe_policy_source(identity[1])
    if not _same_source(observed, source) or not _dependency_matches(
        dependency_loader,
        dependency_version,
    ):
        _rollback_publication(identity, publication, observed)
        return False
    return True


# 在稳定读取次数耗尽后清除缓存，并记录策略持续变化导致的不可用状态。
def _commit_unstable(identity: tuple[str, Path]) -> None:
    source = _probe_policy_source(identity[1])
    state = _PolicyState(
        status="unavailable",
        reason="unstable",
        fingerprint=f"unstable:{source.fingerprint}",
    )
    with _lock:
        previous = _states.get(identity)
        _drop_other_policy_states(identity)
        _states[identity] = state
        _cache.pop(identity, None)
    if previous != state:
        _warn_policy_unavailable(identity, "unstable", "policy_file_invalid")


# 按内容和依赖指纹加载策略，稳定性校验失败时拒绝复用旧授权。
def load_policy_file(
    policy_name: str,
    path: str | Path,
    parser: Callable[[str], T],
    *,
    dependency_version_loader: Callable[[], str] | None = None,
) -> T:
    """按内容指纹加载策略，不复用陈旧的授权状态。"""

    identity = _identity(policy_name, Path(path))
    # 单个策略的加载串行化；文件和依赖 I/O 不占用共享注册表锁。
    with _identity_lock(identity):
        for _attempt in range(_MAX_STABLE_READ_ATTEMPTS):
            dependency_value, dependency_error = _dependency_version(
                dependency_version_loader
            )
            source = _probe_policy_source(identity[1])
            if dependency_error is not None:
                if not _publish_unavailable_if_stable(
                    identity,
                    source,
                    reason="dependency_unavailable",
                    event="policy_file_invalid",
                    dependency_loader=dependency_version_loader,
                    dependency_must_be_unavailable=True,
                ):
                    continue
                raise PolicyUnavailableError(
                    identity[0],
                    identity[1],
                    "dependency_unavailable",
                ) from dependency_error
            if source.status != "available":
                reason = source.status
                event = "policy_file_missing" if reason == "missing" else "policy_file_invalid"
                if not _publish_unavailable_if_stable(
                    identity,
                    source,
                    reason=reason,
                    event=event,
                ):
                    continue
                error = PolicyUnavailableError(identity[0], identity[1], reason)
                if source.error is not None:
                    raise error from source.error
                raise error

            with _lock:
                cached = _cache.get(identity)
            if (
                cached is not None
                and cached.fingerprint == source.fingerprint
                and cached.dependency_version == dependency_value
            ):
                if _publish_available_if_stable(
                    identity,
                    source,
                    cached.value,
                    dependency_version=dependency_value,
                    dependency_loader=dependency_version_loader,
                ):
                    return cached.value  # type: ignore[return-value]
                continue

            assert source.text is not None
            try:
                value = parser(source.text)
            except PolicyUnavailableError:
                raise
            except Exception as exc:
                if not _publish_unavailable_if_stable(
                    identity,
                    source,
                    reason="invalid",
                    event="policy_file_invalid",
                ):
                    continue
                raise PolicyUnavailableError(identity[0], identity[1], "invalid") from exc

            if _publish_available_if_stable(
                identity,
                source,
                value,
                dependency_version=dependency_value,
                dependency_loader=dependency_version_loader,
            ):
                return value

        _commit_unstable(identity)
        raise PolicyUnavailableError(identity[0], identity[1], "unstable")


# 在锁内复制策略状态，并按策略名汇总当前可用性快照。
def policy_readiness_snapshot() -> dict[str, object]:
    with _lock:
        states = list(_states.items())
    policies: dict[str, dict[str, str]] = {}
    for (policy_name, _path), state in states:
        current = policies.get(policy_name)
        if current is not None and current["status"] == "unavailable":
            continue
        payload = {"status": state.status}
        if state.reason is not None:
            payload["reason"] = state.reason
        policies[policy_name] = payload
    return {
        "ready": bool(policies) and all(
            policy["status"] == "available" for policy in policies.values()
        ),
        "policies": dict(sorted(policies.items())),
    }


# 按可选策略名和路径清除授权缓存及就绪状态。
def clear_policy_availability_state(
    policy_name: str | None = None,
    path: str | Path | None = None,
) -> None:
    resolved_path = Path(path).expanduser().resolve(strict=False) if path is not None else None
    with _lock:
        identities = [
            identity
            for identity in set(_cache) | set(_states)
            if (policy_name is None or identity[0] == policy_name)
            and (resolved_path is None or identity[1] == resolved_path)
        ]
        for identity in identities:
            _cache.pop(identity, None)
            _states.pop(identity, None)
