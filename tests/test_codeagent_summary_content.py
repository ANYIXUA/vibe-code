import json

import pytest

from app.services.codeagent_report_summary import build_summary_input, format_summary


def test_summary_includes_only_questions_and_published_answers_in_order():
    turns = [
        {"query": "第一次", "status": "completed", "final_answer": "答复", "tools": ["原始日志"]},
        {"query": "追问", "status": "failed", "final_answer": "调试信息"},
        {"query": "重试", "status": "completed", "final_answer": "原始报告", "token": "secret"},
    ]
    assert json.loads(build_summary_input(turns)) == [
        {"question": "第一次", "answer": "答复"},
        {"question": "追问"},
        {"question": "重试", "answer": "原始报告"},
    ]


@pytest.mark.parametrize("sensitive", [
    "Authorization: Bearer private123", "cookie: SID=private123; Path=/",
    "api_key=private123", '{"token":"private123"}', "密码：private123",
    "private123@example.org", "https://name:private123@example.org/path",
    "credential=private123", "private_key=private123", "eyJabcdefgh.abcdefgh.private123",
    '--token "key private123"', "--api-key private123", "ghp_private123abcdefghijklmnopqrstuvwx987654",
    "-----BEGIN PRIVATE KEY-----\nprivate123\n-----END PRIVATE KEY-----",
])
def test_summary_masks_credentials_before_serializing_questions_and_reports(sensitive):
    text = build_summary_input([{
        "query": f"问题 {sensitive}", "status": "completed", "final_answer": f"结论 {sensitive}",
    }])
    assert "private123" not in text
    assert "问题" in text and "结论" in text


def test_markdown_omits_empty_sections_and_masks_generated_secrets():
    assert format_summary({
        "title": "排查", "overview": "分析超时", "conclusions": "修复完成",
        "evidence": "  ", "risks": "token=private123",
    }) == "# 排查\n\n## 任务概述\n\n分析超时\n\n## 关键结论\n\n修复完成\n\n## 未完成与风险\n\ntoken=[REDACTED]\n"


@pytest.mark.parametrize("invalid", [None, [], {}, {"title": "无内容"}, {"overview": "无标题"},
                                     {"title": "标题\n## 伪造的小节", "overview": "内容"},
                                     {"title": "格式错误", "overview": ["非文本"]}])
def test_unusable_summary_is_not_downloadable(invalid):
    with pytest.raises(ValueError):
        format_summary(invalid)


def test_summary_is_text_and_cannot_embed_remote_images_in_the_download():
    markdown = format_summary({
        "title": "报告 ![外部](https://example.invalid/a)",
        "overview": "<img src='https://example.invalid/b'>",
    })
    assert "![" not in markdown and "<img" not in markdown
