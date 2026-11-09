"""Offline regression tests for the independent evidence gate."""

from hashlib import sha256
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analysis


class EvidenceChecks(unittest.TestCase):
    def exchange_pair(self):
        config = {"model": "pinned-model", "endpoint": "https://example.invalid/chat"}
        request = json.dumps({"model": config["model"], "stream": False})
        response = json.dumps({
            "model": config["model"], "id": "request-1", "choices": [{"finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        })
        start = {
            "case_id": "dev-1", "exchange": 1, "attempt": 1, "logical_call": 1,
            "endpoint": config["endpoint"], "response_complete": False, "reserved_cny": 0.01,
            "request_body_utf8": request, "request_sha256": sha256(request.encode()).hexdigest(),
            "started_at_utc": "2026-11-06T12:00:00+00:00",
        }
        terminal = start | {
            "response_complete": True, "response_body_utf8": response, "status": 200,
            "response_sha256": sha256(response.encode()).hexdigest(), "known_usage": [2, 3],
            "returned_model": config["model"], "request_id": "request-1",
            "guard_charge_cny": 0.000028, "latency_ms": 10.0,
            "finished_at_utc": "2026-11-06T12:00:00.010+00:00",
        }
        return config, start, terminal

    def test_exchange_accepts_verified_complete_response(self):
        config, start, terminal = self.exchange_pair()
        self.assertEqual(analysis.verify_http_exchange(start, terminal, config)["id"], "request-1")

    def test_exchange_rejects_response_body_with_old_hash(self):
        config, start, terminal = self.exchange_pair()
        terminal["response_body_utf8"] += " "
        with self.assertRaisesRegex(ValueError, "response_sha256"):
            analysis.verify_http_exchange(start, terminal, config)

    def test_exchange_rejects_wrong_case_binding(self):
        config, start, terminal = self.exchange_pair()
        terminal["case_id"] = "different-case"
        with self.assertRaisesRegex(ValueError, "case_id"):
            analysis.verify_http_exchange(start, terminal, config)

    def test_exchange_rejects_archived_usage_conflict(self):
        config, start, terminal = self.exchange_pair()
        terminal["known_usage"] = [2, 4]
        with self.assertRaisesRegex(ValueError, "known_usage"):
            analysis.verify_http_exchange(start, terminal, config)

    def test_paired_uses_both_valid_denominator_and_preserves_invalid_transitions(self):
        def case(outcome, path, stop="completed"):
            return {
                "outcome": outcome, "path": path, "terminal": ["completed", stop],
                "duration_ms": 1.0, "trace_path": "test.json", "http_exchanges": [1],
            }

        order = ["a", "b", "c"]
        left = {"a": case("Pass", []), "b": case("Fail", []), "c": case("Invalid", ["x"], "model_timeout")}
        right = {"a": case("Pass", []), "b": case("Pass", ["x"]), "c": case("Fail", ["x"])}
        result = analysis.paired_analysis(order, left, right)
        self.assertEqual(result["pass_buckets"], {
            "both_pass": 1, "only_run_01_pass": 0, "only_run_02_pass": 1, "neither_pass": 1,
        })
        self.assertEqual(result["pass_fail_change_both_valid"], {"count": 1, "denominator": 2, "rate": 0.5})
        self.assertEqual(result["state_mismatch_all_pairs"]["count"], 2)
        self.assertEqual(result["state_mismatch_all_pairs"]["denominator"], 3)
        self.assertEqual(result["tool_path_mismatch"]["count"], 1)
        self.assertEqual(result["terminal_mismatch"]["count"], 1)


if __name__ == "__main__":
    unittest.main()
