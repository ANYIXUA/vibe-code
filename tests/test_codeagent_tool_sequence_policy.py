from __future__ import annotations

from app.services.codeagent_context import assemble_context
from app.services.codeagent_verifier import verify_completion


def _context(observations):
    return assemble_context(
        {
            "user_query": "modify app/main.py",
            "tenant_id": "tenant-a",
            "permission_tags": ["public", "workspace:write"],
            "dynamic_observations": observations,
        },
        budget=2000,
    )


def _patch_observation():
    return {
        "tool_call_id": "patch-1",
        "tool_name": "apply_patch",
        "status": "succeeded",
        "result": {"summary": "patched", "changed_files": ["app/main.py"]},
    }


def test_verifier_requires_diff_and_test_or_build_after_successful_patch() -> None:
    result = verify_completion(_context([_patch_observation()]), "修改已经完成。")

    assert result.accepted is False
    assert "PATCH_DIFF_NOT_VERIFIED" in result.reason_codes
    assert "PATCH_TEST_NOT_VERIFIED" in result.reason_codes
    assert result.required_next_actions == ("git_diff", "run_test_or_build")


def test_verifier_requires_checks_after_patch_outside_recent_observations() -> None:
    observations = [
        {"tool_call_id": "old-diff", "tool_name": "git_diff", "status": "succeeded", "result": {}},
        {"tool_call_id": "old-test", "tool_name": "run_test", "status": "succeeded", "result": {}},
        _patch_observation(),
        *(
            {
                "tool_call_id": f"search-{index}",
                "tool_name": "search_code",
                "status": "succeeded",
                "result": {"hits": [{"path": f"app/source{index}.py", "content": "source evidence"}]},
            }
            for index in range(12)
        ),
    ]

    result = verify_completion(
        _context(observations), "修改已经完成。", tool_observations=iter(observations)
    )

    assert result.accepted is False
    assert "PATCH_DIFF_NOT_VERIFIED" in result.reason_codes
    assert "PATCH_TEST_NOT_VERIFIED" in result.reason_codes
    assert result.required_next_actions == ("git_diff", "run_test_or_build")


def test_verifier_still_requires_test_after_diff() -> None:
    result = verify_completion(
        _context(
            [
                _patch_observation(),
                {
                    "tool_call_id": "diff-1",
                    "tool_name": "git_diff",
                    "status": "succeeded",
                    "result": {"summary": "diff inspected", "citation": "diff:app/main.py"},
                },
            ]
        ),
        "修改已经完成。",
    )

    assert result.accepted is False
    assert "PATCH_DIFF_NOT_VERIFIED" not in result.reason_codes
    assert "PATCH_TEST_NOT_VERIFIED" in result.reason_codes


def test_verifier_accepts_patch_only_after_later_diff_and_successful_test() -> None:
    result = verify_completion(
        _context(
            [
                _patch_observation(),
                {
                    "tool_call_id": "diff-1",
                    "tool_name": "git_diff",
                    "status": "succeeded",
                    "result": {"summary": "diff inspected", "citation": "diff:app/main.py"},
                },
                {
                    "tool_call_id": "test-1",
                    "tool_name": "run_test",
                    "status": "succeeded",
                    "result": {"summary": "tests passed", "test_summary": "1 passed"},
                },
            ]
        ),
        "修改已经完成，tests passed。",
    )

    assert result.accepted is True


def test_verifier_rejects_success_claim_when_post_patch_test_failed() -> None:
    result = verify_completion(
        _context(
            [
                _patch_observation(),
                {
                    "tool_call_id": "diff-1",
                    "tool_name": "git_diff",
                    "status": "succeeded",
                    "result": {"summary": "diff inspected"},
                },
                {
                    "tool_call_id": "test-1",
                    "tool_name": "run_test",
                    "status": "failed",
                    "result": {"summary": "1 failed", "test_summary": "1 failed"},
                },
            ]
        ),
        "修改成功，所有 tests passed。",
    )

    assert result.accepted is False
    assert "PATCH_TEST_FAILED" in result.reason_codes
