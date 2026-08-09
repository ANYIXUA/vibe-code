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
_generations: dict[tuple[str, Path], int] = {}


def _identity(policy_name: str, path: Path) -> tuple[str, Path]:
    return policy_name.strip(), path.expanduser().resolve(strict=False)


def _record_failure(
    identity: tuple[str, Path],
    *,
    generation: int,
    fingerprint: str,
    reason: str,
    event: str,
) -> bool:
    state = _PolicyState(status="unavailable", reason=reason, fingerprint=fingerprint)
    with _lock:
        if _generations.get(identity) != generation:
            return False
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
    return True


def _begin_load(identity: tuple[str, Path]) -> int:
    with _lock:
        generation = _generations.get(identity, 0) + 1
        _generations[identity] = generation
        return generation


def _source_snapshot(path: Path) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8")
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _source_matches(path: Path, fingerprint: str) -> bool:
    try:
        _text, current_fingerprint = _source_snapshot(path)
    except OSError:
        return False
    return current_fingerprint == fingerprint


def load_policy_file(policy_name: str, path: str | Path, parser: Callable[[str], T]) -> T:
    """Load a policy by content fingerprint and never reuse stale authorization state."""

    identity = _identity(policy_name, Path(path))
    while True:
        generation = _begin_load(identity)
        try:
            text, fingerprint = _source_snapshot(identity[1])
        except FileNotFoundError as exc:
            if _record_failure(
                identity,
                generation=generation,
                fingerprint="missing",
                reason="missing",
                event="policy_file_missing",
            ):
                raise PolicyUnavailableError(identity[0], identity[1], "missing") from exc
            continue
        except OSError as exc:
            if _record_failure(
                identity,
                generation=generation,
                fingerprint=f"unreadable:{type(exc).__name__}",
                reason="unreadable",
                event="policy_file_invalid",
            ):
                raise PolicyUnavailableError(identity[0], identity[1], "unreadable") from exc
            continue

        with _lock:
            if _generations.get(identity) != generation:
                continue
            cached = _cache.get(identity)
            if cached is not None and cached.fingerprint == fingerprint:
                for other in [
                    key for key in _states if key[0] == identity[0] and key != identity
                ]:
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
            with _lock:
                is_current = _generations.get(identity) == generation
            if is_current:
                raise
            continue
        except Exception as exc:
            if not _source_matches(identity[1], fingerprint):
                continue
            if _record_failure(
                identity,
                generation=generation,
                fingerprint=fingerprint,
                reason="invalid",
                event="policy_file_invalid",
            ):
                raise PolicyUnavailableError(identity[0], identity[1], "invalid") from exc
            continue

        if not _source_matches(identity[1], fingerprint):
            continue
        with _lock:
            if _generations.get(identity) != generation:
                continue
            _cache[identity] = _CachedPolicy(fingerprint=fingerprint, value=value)
            for other in [
                key for key in _states if key[0] == identity[0] and key != identity
            ]:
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
            for identity in set(_cache) | set(_states) | set(_generations)
            if (policy_name is None or identity[0] == policy_name)
            and (resolved_path is None or identity[1] == resolved_path)
        ]
        for identity in identities:
            _cache.pop(identity, None)
            _states.pop(identity, None)
            _generations.pop(identity, None)
