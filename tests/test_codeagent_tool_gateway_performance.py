import pytest

pytestmark = pytest.mark.usefixtures("bound_test_runtime")

from app.cli.benchmark_tool_gateway import benchmark_gateway


def test_t1_gateway_preflight_overhead_stays_within_budget() -> None:
    report = benchmark_gateway(iterations=500, tool_tier="T1")

    assert report.iterations == 500
    assert report.tool_tier == "T1"
    assert report.gateway_p95_ms >= 0
    assert report.preflight_overhead_percent <= 15.0
    assert report.sync_transaction_count == 0
    assert report.detailed_audit_insert_count == 0
    assert report.passed is True
