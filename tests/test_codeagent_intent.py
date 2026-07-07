from app.services.codeagent_intent import classify_codeagent_intent


def test_short_technical_concept_question_routes_to_general_knowledge() -> None:
    intent = classify_codeagent_intent("404not found\u662f\u4ec0\u4e48\u610f\u601d")

    assert intent.intent == "general_knowledge"
    assert intent.need_rag is False
    assert intent.retrieval_scopes == []
    assert intent.executable_tools == []
    assert intent.human_review_required is False


def test_status_code_meaning_with_negated_project_context_routes_to_general_knowledge() -> None:
    intent = classify_codeagent_intent(
        "\u6211\u53ea\u662f\u60f3\u77e5\u9053\u63a5\u53e3\u62a5\u9519404\u7684\u542b\u4e49\uff0c"
        "\u4e0d\u662f\u8981\u6392\u67e5\u672c\u9879\u76ee"
    )

    assert intent.intent == "general_knowledge"
    assert intent.need_rag is False
    assert intent.retrieval_scopes == []
    assert intent.executable_tools == []


def test_short_greeting_routes_to_direct_general_answer() -> None:
    intent = classify_codeagent_intent("你好")

    assert intent.intent == "general_knowledge"
    assert intent.need_rag is False
    assert intent.retrieval_scopes == []
    assert intent.executable_tools == []
    assert intent.human_review_required is False


def test_classifies_chinese_debug_query_with_scopes_and_reasons() -> None:
    intent = classify_codeagent_intent("接口 /api/v1/code-agent/tasks 报错 422，帮我排查")

    assert intent.intent == "code_debug"
    assert intent.normalized_query == "接口 /api/v1/code-agent/tasks 报错 422,帮我排查"
    assert intent.entities["api_path"] == "/api/v1/code-agent/tasks"
    assert intent.entities["status_code"] == "422"
    assert "code" in intent.retrieval_scopes
    assert "api_docs" in intent.retrieval_scopes
    assert "log_query" in intent.executable_tools
    assert "error_code_query" in intent.executable_tools
    assert intent.confidence >= 0.6
    assert any(item["intent"] == "code_debug" for item in intent.reason)


def test_classifies_readonly_data_query_with_sql_policy() -> None:
    intent = classify_codeagent_intent("select id, username from user_accounts")

    assert intent.intent == "data_query"
    assert intent.entities["table"] == "user_accounts"
    assert intent.risk_level == "medium"
    assert "schema" in intent.retrieval_scopes
    assert "readonly_sql_query" in intent.executable_tools
    assert intent.tool_policies["readonly_sql_query"]["risk_level"] == "medium"
    assert intent.tool_policies["readonly_sql_query"]["permission_action"] == "ask"
    assert intent.tool_policies["readonly_sql_query"]["requires_human_confirm"] is True


def test_classifies_generation_query_as_retrieval_only() -> None:
    intent = classify_codeagent_intent("帮我生成 CodeAgent 的测试用例")

    assert intent.intent == "code_generation"
    assert intent.risk_level == "medium"
    assert "standards" in intent.retrieval_scopes
    assert intent.executable_tools == []


def test_normalizes_fullwidth_case_and_scores_best_route() -> None:
    intent = classify_codeagent_intent("  SELECT　ID FROM　USER_ACCOUNTS  ")

    assert intent.normalized_query == "select id from user_accounts"
    assert intent.intent == "data_query"
    assert intent.entities["table"] == "user_accounts"
    assert intent.reason[0]["intent"] == "data_query"
    assert intent.reason[0]["score"] > 0


def test_low_confidence_query_requires_human_review() -> None:
    intent = classify_codeagent_intent("嗯？")

    assert intent.intent == "code_explain"
    assert intent.confidence < 0.4
    assert intent.human_review_required is True
    assert intent.executable_tools == []
