from __future__ import annotations

import asyncio

import pytest

from app.core.runtime import RuntimeContextNotBound, RuntimeResources, bind_runtime, get_runtime


def test_runtime_is_available_only_inside_its_bound_context(make_test_runtime) -> None:
    resources = make_test_runtime()

    with pytest.raises(RuntimeContextNotBound):
        get_runtime()

    with bind_runtime(resources):
        assert get_runtime() is resources

    with pytest.raises(RuntimeContextNotBound):
        get_runtime()


def test_nested_runtime_bindings_restore_the_outer_runtime(make_test_runtime) -> None:
    outer_resources = make_test_runtime()
    inner_resources = make_test_runtime()

    with bind_runtime(outer_resources):
        with bind_runtime(inner_resources):
            assert get_runtime() is inner_resources
        assert get_runtime() is outer_resources


async def _read_runtime(resources: RuntimeResources) -> bool:
    return get_runtime() is resources


async def _child_reads_bound_runtime(resources: RuntimeResources) -> bool:
    with bind_runtime(resources):
        return await asyncio.create_task(_read_runtime(resources))


def test_async_child_inherits_parent_runtime_binding(make_test_runtime) -> None:
    assert asyncio.run(_child_reads_bound_runtime(make_test_runtime())) is True
