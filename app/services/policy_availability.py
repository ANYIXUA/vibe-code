from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import TypeVar


T = TypeVar("T")
logger = logging.getLogger(__name__)


class PolicyUnavailableError(RuntimeError):
    """A required authorization control could not be loaded safely."""

    def __init__(self, policy_name: str, path: Path, reason: str) -> None:
        self.policy_name = policy_name
        self.path = path
        self.reason = reason
        super().__init__(f"Policy {policy_name!r} is unavailable.")


@dataclass(frozen=True)
class _CachedPolicy:
    fingerprint: str
    value: object


@dataclass(frozen=True)
class _PolicyState:
    status: str
    reason: str | None
    fingerprint: str


_lock = RLock()
_cache: dict[tuple[str, Path], _CachedPolicy] = {}
_states: dict[tuple[str, Path], _PolicyState] = {}


def _identity(policy_name: str, path: Path) -> tuple[str, Path]:
    return policy_name.strip(), path.expanduser().resolve(strict=False)


def _record_failure(
    identity: tuple[str, Path],
    *,
    fingerprint: str,
    reason: str,
    event: str,
) -> None:
    state = _PolicyState(status="unavailable", reason=reason, fingerprint=fingerprint)
    with _lock:
        previous = _states.get(identity)
        for other in [key for key in _states if key[0] == identity[0] and key != identity]:
            _states.pop(other, None)
        _states[identity] = state
        _cache.pop(identity, None)
        should_warn = previous != state
    if should_warn:
        logger.warning(
            event,
            extra={
                "event": event,
                "component": "policy",
                "error_code": "POLICY_UNAVAILABLE",
                "metadata": {"policy_name": identity[0], "reason": reason},
            },
        )


def _unavailable(
    identity: tuple[str, Path],
    *,
    fingerprint: str,
    reason: str,
    event: str,
) -> PolicyUnavailableError:
    _record_failure(
        identity,
        fingerprint=fingerprint,
        reason=reason,
        event=event,
    )
    return PolicyUnavailableError(identity[0], identity[1], reason)


def load_policy_file(policy_name: str, path: str | Path, parser: Callable[[str], T]) -> T:
    """Load a policy by content fingerprint and never reuse stale authorization state."""

    identity = _identity(policy_name, Path(path))
    try:
        text = identity[1].read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise _unavailable(
            identity,
            fingerprint="missing",
            reason="missing",
            event="policy_file_missing",
        ) from exc
    except OSError as exc:
        raise _unavailable(
            identity,
            fingerprint=f"unreadable:{type(exc).__name__}",
            reason="unreadable",
            event="policy_file_invalid",
        ) from exc

    fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
    with _lock:
        cached = _cache.get(identity)
        if cached is not None and cached.fingerprint == fingerprint:
            for other in [key for key in _states if key[0] == identity[0] and key != identity]:
                _states.pop(other, None)
            _states[identity] = _PolicyState(
                status="available",
                reason=None,
                fingerprint=fingerprint,
            )
            return cached.value  # type: ignore[return-value]

    try:
        value = parser(text)
    except PolicyUnavailableError:
        raise
    except Exception as exc:
        raise _unavailable(
            identity,
            fingerprint=fingerprint,
            reason="invalid",
            event="policy_file_invalid",
        ) from exc

    with _lock:
        _cache[identity] = _CachedPolicy(fingerprint=fingerprint, value=value)
        for other in [key for key in _states if key[0] == identity[0] and key != identity]:
            _states.pop(other, None)
        _states[identity] = _PolicyState(
            status="available",
            reason=None,
            fingerprint=fingerprint,
        )
    return value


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
