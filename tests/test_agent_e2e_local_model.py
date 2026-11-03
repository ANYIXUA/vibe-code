import json
import socket
import unittest
from unittest.mock import patch

from app.evals.agent_e2e_local_model import LocalToolCallingModel


class _Response:
    def __init__(self, value):
        self.body = json.dumps(value).encode("utf-8")
        self.status = 200

    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]


class _Connection:
    def __init__(self, response, captured=None):
        self.response = response
        self.captured = captured if captured is not None else {}

    def request(self, method, path, body, headers):
        self.captured.update(method=method, path=path, body=json.loads(body), headers=headers)

    def getresponse(self):
        return self.response

    def close(self):
        pass


class LocalModelTests(unittest.TestCase):
    def test_rejects_nonloopback_and_embedded_credentials(self):
        for url in ("https://example.com/v1", "http://192.168.0.5:11434/v1",
                    "http://user:secret@localhost:11434/v1"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "loopback"):
                LocalToolCallingModel(url, "local-qwen", timeout_seconds=5)

    def test_parses_native_tool_call_and_sends_zero_temperature(self):
        answer = {"model": "local-qwen", "choices": [{"message": {
            "tool_calls": [{"id": "tc-1", "type": "function", "function": {
                "name": "error_code_query", "arguments": '{"error_code":"404"}',
            }}],
        }}]}
        captured = {}

        def connection_factory(host, port, timeout):
            self.assertEqual((host, port, timeout), ("127.0.0.1", 11434, 5))
            return _Connection(_Response(answer), captured)

        with patch("http.client.HTTPConnection", side_effect=connection_factory):
            model = LocalToolCallingModel("http://127.0.0.1:11434/v1", "local-qwen", timeout_seconds=5)
            result = model.chat_with_tools(
                messages=[{"role": "user", "content": "404?"}],
                tools=[{"name": "error_code_query", "description": "Error code lookup",
                        "input_schema": {"type": "object", "properties": {"error_code": {"type": "string"}}}}],
                model="do-not-switch-the-evaluation-model",
            )
        self.assertEqual(result.decision.action, "call_tool")
        self.assertEqual(result.decision.tool_call.arguments, {"error_code": "404"})
        self.assertEqual(captured["path"], "/v1/chat/completions")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["body"]["temperature"], 0.0)
        self.assertEqual(captured["body"]["model"], "local-qwen")
        self.assertEqual(captured["body"]["tools"][0]["function"]["name"], "error_code_query")
        self.assertNotIn("tool_choice", captured["body"])

    def test_plain_text_is_safe_finish(self):
        raw = {"model": "local-qwen", "choices": [{"message": {"content": "No tool is needed."}}]}
        def connection_factory(host, port, timeout):
            self.assertEqual(host, "127.0.0.1")  # Never resolve a rewritten localhost hosts entry.
            return _Connection(_Response(raw))

        with patch("http.client.HTTPConnection", side_effect=connection_factory):
            result = LocalToolCallingModel("http://localhost:11434/v1", "local-qwen", 5).chat_with_tools(messages=[], tools=[])
        self.assertEqual(result.decision.action, "finish")
        self.assertEqual(result.decision.final_answer, "No tool is needed.")

    def test_rejects_multiple_tool_calls(self):
        call = {"id": "a", "type": "function", "function": {"name": "x", "arguments": "{}"}}
        raw = {"choices": [{"message": {"tool_calls": [call, call]}}]}
        with patch("http.client.HTTPConnection", return_value=_Connection(_Response(raw))):
            with self.assertRaises(Exception):
                LocalToolCallingModel("http://localhost:11434/v1", "local-qwen", 5).chat_with_tools(messages=[], tools=[])

    def test_rejects_malformed_tool_arguments(self):
        raw = {"choices": [{"message": {"tool_calls": [{"id": "a", "type": "function", "function": {
            "name": "error_code_query", "arguments": "{bad-json",
        }}]}}]}
        with patch("http.client.HTTPConnection", return_value=_Connection(_Response(raw))):
            with self.assertRaises(Exception):
                LocalToolCallingModel("http://localhost:11434/v1", "local-qwen", 5).chat_with_tools(messages=[], tools=[])

    def test_timeout_does_not_echo_transport_secrets(self):
        with patch("http.client.HTTPConnection", side_effect=socket.timeout("SECRET_TOKEN_FROM_PROVIDER")):
            with self.assertRaises(Exception) as caught:
                LocalToolCallingModel("http://localhost:11434/v1", "local-qwen", 5).chat_with_tools(messages=[], tools=[])
        self.assertNotIn("SECRET_TOKEN_FROM_PROVIDER", str(caught.exception))

    def test_http_redirect_cannot_leave_loopback(self):
        response = _Response({"error": "redirect"})
        response.status = 302
        with patch("http.client.HTTPConnection", return_value=_Connection(response)):
            with self.assertRaises(Exception):
                LocalToolCallingModel("http://localhost:11434/v1", "local-qwen", 5).chat_with_tools(messages=[], tools=[])


if __name__ == "__main__":
    unittest.main()
