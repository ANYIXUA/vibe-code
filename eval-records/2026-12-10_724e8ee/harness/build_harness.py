"""Build the WS2-adapted harness copy from the phase-2 original.

Applies exactly two harness-side adaptations (see drift_report.md):
 A1. EvalSuite.model pattern relaxed to also accept "glm-5.1".
 A2. EvalModel gains a stream_chat_with_tools override that applies the
     fixture TOOLS filter on the streaming path (the path AgentRuntime
     actually prefers) and records turn/model accounting there.
Everything else is byte-identical to the original.
"""
from pathlib import Path

SRC = Path("/home/hatch/workspace/eval-phase2/codeagent_loop_eval.py")
DST = Path("/home/hatch/workspace/codeagent-eval-rerun/harness/codeagent_loop_eval.py")

text = SRC.read_text(encoding="utf-8")

old_pattern = 'model: str = Field(pattern=r"^qwen-plus-\\d{4}-\\d{2}-\\d{2}$")'
new_pattern = ('model: str = Field(pattern=r"^(qwen-plus-\\d{4}-\\d{2}-\\d{2}|glm-5\\.1)$")'
               '  # WS2-A1: pattern relaxed to accept glm-5.1 (harness-side only)')
assert text.count(old_pattern) == 1, "A1 anchor not found"
text = text.replace(old_pattern, new_pattern)

anchor = '''    def _post_json(self, path, payload, *, timeout_seconds=None):'''
addition = '''    def stream_chat_with_tools(self, *, messages, tools, model=None, on_progress):
        # WS2-A2: AgentRuntime prefers the streaming path when it is callable;
        # the base-class streaming implementation bypasses the fixture TOOLS
        # filter that chat_with_tools applies, so the model was offered the
        # full production registry (24 tools) instead of the 4 fixture tools.
        # Apply the identical filter here and record the turn/model accounting
        # the streaming path otherwise skips. Transport stays streaming.
        self.turns += 1
        filtered = [tool for tool in tools if tool["name"] in TOOLS]
        response = super().stream_chat_with_tools(messages=messages, tools=filtered,
                                                  model=model, on_progress=on_progress)
        self.response_models.add(str(response.model or ""))
        usage = response.raw.get("usage", {}) if isinstance(response.raw, dict) else {}
        self.cached_tokens.append(usage.get("prompt_tokens_details", {}).get("cached_tokens"))
        return response

'''
assert text.count(anchor) == 1, "A2 anchor not found"
text = text.replace(anchor, addition + anchor)

DST.write_text(text, encoding="utf-8")
print("written", DST, len(text))
