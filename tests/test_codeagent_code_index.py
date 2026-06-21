from app.services.codeagent_code_index import get_code_index_summary, list_api_routes


def test_code_index_discovers_routes_and_symbols() -> None:
    summary = get_code_index_summary()

    assert summary["symbol_count"] > 0
    assert summary["api_route_count"] > 0
    assert summary["call_edge_count"] > 0


def test_code_index_discovers_task_endpoint() -> None:
    routes = list_api_routes()

    assert any(
        route["method"] == "POST"
        and route["path"] == "/tasks"
        and route["handler"] == "queue_codeagent_task"
        for route in routes
    )
