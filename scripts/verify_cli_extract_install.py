"""Smoke-test the installed extract executable from outside the source checkout."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

import app


def verify():
    assert "site-packages" in str(Path(app.__file__).resolve()), app.__file__
    executable = Path(sys.executable).parent / ("codeagent.exe" if os.name == "nt" else "codeagent")
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(("MODEL_", "QWEN_", "GIT_"))}
    with tempfile.TemporaryDirectory(prefix="codeagent-extract-smoke-") as temporary:
        root = Path(temporary) / "普通 文件夹"
        root.mkdir()
        for name in ("first", "第二个"):
            with zipfile.ZipFile(root / f"{name}.zip", "w") as archive:
                archive.writestr("nested/content.txt", f"content for {name}")

        def run():
            return subprocess.run([str(executable), "extract", str(root)], cwd=temporary,
                                  env=environment, capture_output=True, encoding="utf-8", timeout=30)

        first = run()
        assert first.returncode == 0, first.stdout + first.stderr
        assert "成功 2" in first.stdout
        assert (root / "第二个/nested/content.txt").read_text(encoding="utf-8") == "content for 第二个"
        assert len(list(root.glob("*.zip"))) == 2
        (root / "broken.zip").write_bytes(b"not a ZIP")
        second = run()
        assert second.returncode == 1 and "跳过 2" in second.stdout and "失败 1" in second.stdout
        assert not (root / "broken").exists() and not list(root.glob(".codeagent-extract-*"))
        return {"installed_app": str(Path(app.__file__).resolve()), "executable": str(executable),
                "success_exit": first.returncode, "mixed_exit": second.returncode,
                "extracted": 2, "existing_skipped": 2, "corrupt_failed": 1,
                "originals_preserved": True, "git_or_model_configuration": False}


if __name__ == "__main__":
    print(json.dumps(verify(), ensure_ascii=True, indent=2))
