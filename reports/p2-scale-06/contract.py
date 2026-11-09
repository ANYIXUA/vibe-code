"""Development-only exact replay overlay and timeout configuration."""
from dataclasses import replace

from inspect_history import HERE, development_rules, read
from protocol import ProtocolFixture

OVERLAY = HERE / "exact-replay.json"
REQUEST_TIMEOUT = 25
CASE_TIMEOUT = 75


def load_rules():
    rules = development_rules()
    for item in read(OVERLAY):
        rules[item["case_id"]].setdefault("exact_replays", []).append(item)
    return rules


class Scale06Fixture(ProtocolFixture):
    """Map an exact alternate invocation to the existing one-shot fixture."""

    def __call__(self, tool_name, arguments):
        alternate = next((item for item in self.rule.get("exact_replays", ())
                          if item["tool"] == tool_name and item["arguments"] == arguments
                          and item.get("after_key") in {None, *self.consumed}), None)
        if alternate is None:
            return super().__call__(tool_name, arguments)
        before = len(self.matches)
        result = super().__call__(tool_name, alternate["replay_arguments"])
        if len(self.matches) > before:
            self.matches[-1]["scale06_replay"] = alternate["id"]
        return replace(result, payload=dict(arguments))

