"""Run outside the checkout with a fresh environment containing the built wheel.

Uses the installed console entrypoint and real model gateway with an in-memory
provider transport. No model credentials or running service stack are needed.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from importlib.metadata import distribution
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import app


def verify() -> dict:
    assert "site-packages" in str(Path(app.__file__).resolve()), app.__file__
    entry, = [entry for entry in distribution("codeagent-local").entry_points if entry.name == "codeagent"]
    main = entry.load()
    with TemporaryDirectory(prefix="codeagent-installed-") as directory:
        root = Path(directory) / "本地 working tree"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
        source = root / "sample.py"
        source.write_bytes(b"answer = 41\n")
        before = hashlib.sha256(source.read_bytes()).hexdigest()
        check = [sys.executable, "-c", "from sample import answer; assert answer == 42; print('verified')"]
        allow = Path(directory) / "allow.json"
        allow.write_text(json.dumps([check]), encoding="utf-8")
        steps = iter([
            ("view_source_code", {"file_path": "sample.py"}),
            ("apply_patch", {"operation": "replace", "file_path": "sample.py", "expected_hash": before,
                             "old_text": "41", "new_text": "42"}),
            ("git_diff", {}), ("run_test", {"argv": check}), None,
        ])
        calls = []

        def provider(request, **kwargs):
            assert request.full_url == "https://model.example.invalid/v1/chat/completions"
            payload = json.loads(request.data)
            calls.append(payload)
            step = next(steps)
            if step:
                name, arguments = step
                message = {"role": "assistant", "content": None, "tool_calls": [{
                    "id": f"call-{len(calls)}", "type": "function", "function": {
                        "name": name, "arguments": json.dumps(arguments),
                    },
                }]}
            else:
                message = {"role": "assistant", "content": "本地改动完成。"}
            return BytesIO(json.dumps({"model": "fixture", "choices": [{"message": message}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 30}}).encode())

        def forbidden(*args, **kwargs):
            raise AssertionError("The installed CLI accessed server infrastructure")

        settings = {"MODEL_API_KEY": "fixture-only", "MODEL_BASE_URL": "https://model.example.invalid/v1",
                    "MODEL_CHAT_MODEL": "fixture", "MODEL_MAX_RETRIES": "0"}
        stdout, stderr = StringIO(), StringIO()
        with patch.dict(os.environ, settings), patch("urllib.request.urlopen", provider), \
                patch("app.core.runtime.get_runtime", forbidden), \
                patch("app.services.codeagent_agent_runtime.get_runtime", forbidden), \
                patch("app.core.runtime.create_database_engine", forbidden), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["run", "修改 sample.py 并运行测试", "--workspace", str(root), "--allow-tests", str(allow)])
        report = stdout.getvalue()
        assert code == 0, report
        assert source.read_bytes() == b"answer = 42\n"
        assert "passed" in report and "sample.py" in report and "工作树" in stderr.getvalue()
        assert "tool_call_completed" not in report
        return {"installed_app": str(Path(app.__file__).resolve()), "exit_code": code,
                "model_transport": "scripted", "provider_requests": len(calls),
                "changed_files": ["sample.py"], "check": "passed", "server_factory_calls": 0}


if __name__ == "__main__":
    print(json.dumps(verify(), ensure_ascii=True, indent=2))
