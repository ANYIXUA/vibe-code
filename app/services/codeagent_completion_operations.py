"""Translate explicit workspace requests and legacy prose claims into checks on recorded operations."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping

from app.services.codeagent_evidence import changed_paths, workspace_path
from app.services.codeagent_tool_claims import visible_assertion_text


def _recorded_test_runner(argv: list[object]) -> str:
    executable = str(argv[0]).replace("\\", "/").rsplit("/", 1)[-1].casefold()
    if executable in ("npm", "npm.cmd") and (argv[1:2] == ["test"] or argv[1:3] == ["run", "test"]):
        return "npm"
    if executable in ("pytest", "pytest.exe") or (
        re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", executable) and argv[1:3] == ["-m", "pytest"]
    ):
        return "pytest"
    return ""


@dataclass(frozen=True)
class CompletionOperation:
    tool: str
    path: str = ""
    runner: str = ""

    def matches(self, observation: Mapping[str, object]) -> bool:
        if observation.get("tool_name") != self.tool:
            return False
        result = observation.get("result") or {}
        layers = [result, result.get("data")] if isinstance(result, dict) else []
        paths = {observation["operation_target"]} if observation.get("operation_target") else set()
        recorded_runner = "pytest"  # The built-in run_test uses pytest and older receipts omit argv.
        changed = changed_paths(observation) if self.tool == "apply_patch" else None
        if changed is not None:
            return bool(changed) and (not self.path or workspace_path(self.path) in changed)
        for layer in layers:
            if not isinstance(layer, dict):
                continue
            if not paths:
                paths.update(p for p in (layer.get("test_target"), layer.get("file_path"), layer.get("path"))
                             if isinstance(p, str))
            argv = layer.get("argv")
            if self.runner and isinstance(argv, list) and argv:
                recorded_runner = _recorded_test_runner(argv)
        return (not self.runner or self.runner == recorded_runner) and (
            not self.path or workspace_path(self.path) in {workspace_path(p) for p in paths})


_CLAUSES = re.compile(r"[。！？!?，,；;\n]|\.(?=\s|$)")
_FILE = re.compile(r"/?(?:[\w.-]+[/\\])*[\w-]+\.[A-Za-z0-9_]+(?:::[A-Za-z0-9_]+)*", re.ASCII)
_PREFIX = re.compile(r"^\s*(?:[-*]\s+)?(?:(?:请|麻烦|帮我|给我|实际|先|再|直接|"
                     r"在(?:当前|这个|本)?(?:仓库|项目|工作区)(?:内|里|中)?)\s*)*"
                     r"(?:(?:please|(?:can|could|would) you(?: please)?)\s+)?", re.I)
_HOW_TO = re.compile(r"(?:如何|怎么|怎样|什么(?:准备|条件)|是什么意思|的(?:步骤|原理|方法)|"
                     r"\b(?:what (?:does|is|are)|how (?:do|does|can|should)|what .* mean)\b)", re.I)
_RUN = r"(?:(?:运行|执行|跑)(?:了|过)?(?:一下|一遍|一次)?\s*|(?:run|ran|execute[ds]?)\s+)"
_TEST = re.compile(_RUN + r"(?:(?:所有|全部|单元|项目|本地|回归|自动化)*(?:测试|单测)|"
                   r"(?:(?:the|all|unit|project|regression)\s+)*tests?\b|"
                   r"(?P<pytest>(?:python(?:3)?\s+-m\s+)?pytest\b)|(?P<npm>npm\s+(?:run\s+)?test\b))", re.I)
_BUILD = re.compile(r"(?:" + _RUN + r"(?:构建|(?:the\s+)?build\b|npm\s+run\s+build\b)|"
                    r"(?:构建|编译)(?:了|一下)?(?:项目|仓库|工程)|(?:build|built|compile[ds]?)\s+(?:the|this)\s+(?:project|repo)\b)", re.I)
_EDIT = re.compile(r"(?:修改|编辑|修复|更新|保存)(?:了|过|一下)?\s*|(?:edit(?:ed)?|modif(?:y|ied)|patch(?:ed)?|update[d]?|save[d]?)\s+", re.I)
_PAST = re.compile(r"^(?:(?:我(?:们)?|本轮|本次|刚才)\s*)?(?:(?:已经|已|刚刚|确实)\s*|"
                   r"(?=(?:修改|编辑|修复|更新|保存|运行|执行|跑)(?:了|过)))|"
                   r"^(?:(?:I|we)\s+(?:(?:have|just|already|also|successfully)\s+)*"
                   r"(?=(?:edited|modified|patched|updated|saved|ran|executed|built|compiled)\b))", re.I)
_AUTHORING = re.compile(r"写|生成|实现|(?:write|implement|generate)\b", re.I)


def _operations(phrase: str) -> tuple[CompletionOperation, ...]:
    paths = list(_FILE.finditer(phrase))
    targets = [paths[0].group()] if paths else [""]
    for previous, current in zip(paths, paths[1:]):
        if not re.fullmatch(r"\s*(?:和|与|及|以及|、|and|,)\s*", phrase[previous.end():current.start()], re.I):
            break
        targets.append(current.group())
    test = _TEST.match(phrase)
    if test:
        return tuple(CompletionOperation("run_test", path, test.lastgroup or "") for path in targets)
    if _BUILD.match(phrase):
        return (CompletionOperation("run_build"),)
    edit = _EDIT.match(phrase)
    if edit and (paths or re.match(r"(?:这个|当前|本)?(?:仓库|项目|文件)|(?:the|this)\s+(?:file|repository|repo)\b",
                                   phrase[edit.end():], re.I)):
        return tuple(CompletionOperation("apply_patch", path) for path in targets)
    return ()


def requested_operations(query: str) -> tuple[CompletionOperation, ...]:
    operations = []
    for clause in _CLAUSES.split(visible_assertion_text(query)):
        for part in re.split(r"并且|然后|并(?!不)|\band(?: then)?\b(?!\s+`?[\w./-]+\.\w+)", clause.strip(), flags=re.I):
            verb = _PREFIX.sub("", part).strip().replace("`", "")
            if _HOW_TO.search(verb):
                break
            requested = _operations(verb)
            if requested:
                operations.extend(requested)
            elif verb and not _AUTHORING.match(verb):
                break
    return tuple(dict.fromkeys(operations))


def reported_operations(visible_answer: str) -> tuple[CompletionOperation, ...]:
    operations = []
    for clause in _CLAUSES.split(visible_answer):
        for part in re.split(r"但是|不过|然而|但|\bbut\b", clause, flags=re.I):
            phrase = part.strip(" -*#").replace("`", "")
            assertion = _PAST.match(phrase)
            if assertion:
                operations.extend(_operations(phrase[assertion.end():].strip()))
    return tuple(dict.fromkeys(operations))
