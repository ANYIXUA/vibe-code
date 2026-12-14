"""Select and load allowlisted skills for new tasks."""

from hashlib import sha256
from pathlib import Path
import re

import yaml

from app.services.codeagent_intent import normalize_query


_SKILLS_ROOT = Path(__file__).resolve().parents[1] / "skills"
_BUILTIN_SKILLS = {
    "alarm-diagnosis": _SKILLS_ROOT / "alarm-diagnosis" / "SKILL.md",
    "config-drift-restore": _SKILLS_ROOT / "config-drift-restore" / "SKILL.md",
    "code-explain": _SKILLS_ROOT / "code-explain" / "SKILL.md",
    "code-write": _SKILLS_ROOT / "code-write" / "SKILL.md",
}
_MAX_SKILL_BYTES = 8192

_CODE_WRITE_CREATION = (
    re.compile(
        r"(?:请|麻烦)?\s*(?:(?:用|使用)\s*[a-z][a-z0-9+#./-]{0,19}\s*)?"
        r"(?:帮我|给我|替我|为我)?\s*(?:写|做|开发|搭建|实现|创建|生成)\s*"
        r"(?:一个|一款|一套|个)"
        r"(?!\s*(?:[a-z][a-z0-9+#./-]{0,19}\s*)?(?:函数|方法|脚本|组件|模块|接口))"
        r"\s*[^,!?。.;:]{0,40}(?:助手|机器人|小程序|应用|网站|平台|系统|app)(?:吧|好吗)?"
    ),
    re.compile(
        r"(?:please\s+)?(?:build|create|make|write|develop)\s+(?:me\s+)?(?:a|an)\s+"
        r"(?!.*\b(?:function|script|class|method|module|example)\b)[a-z0-9_ +'\-]{0,48}"
        r"(?:assistant|application|app|website|platform|system|bot)"
    ),
)

_CODE_WRITE_CONTINUATION = (
    re.compile(
        r"(?:请\s*)?(?:继续|接着|下一步)[,\s:]*(?:帮我|给我)?\s*"
        r"(?:添加|增加|新增|加上?|补上?|实现|开发|扩展)\s*\S"
    ),
    re.compile(
        r"(?:please\s+)?(?:continue\s+(?:by\s+)?|next[,:]?\s+)"
        r"(?:add(?:ing)?|implement(?:ing)?|extend(?:ing)?)\s+\S"
    ),
)


def infer_skill_snapshot(query: str, parent_snapshot: dict[str, str] | None = None) -> dict[str, str] | None:
    normalized = normalize_query(query).rstrip(" .!?。")
    if any(pattern.fullmatch(normalized) for pattern in _CODE_WRITE_CREATION):
        return load_skill("code-write")
    if parent_snapshot and parent_snapshot.get("name") == "code-write" and any(
        pattern.match(normalized) for pattern in _CODE_WRITE_CONTINUATION
    ):
        return dict(parent_snapshot)
    return None


def load_skill(name: str) -> dict[str, str]:
    path = _BUILTIN_SKILLS[name]
    with path.open("rb") as stream:
        raw = stream.read(_MAX_SKILL_BYTES + 1)
    if len(raw) > _MAX_SKILL_BYTES:
        raise ValueError("Skill file exceeds 8 KiB")

    lines = raw.decode("utf-8-sig").splitlines()
    if not lines or lines[0] != "---":
        raise ValueError("Skill frontmatter is missing")
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise ValueError("Skill frontmatter is not closed") from exc

    header = yaml.safe_load("\n".join(lines[1:end]))
    if not isinstance(header, dict) or header.get("name") != name:
        raise ValueError("Skill name does not match its registration")

    description = header.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise ValueError("Skill description is invalid")

    metadata = header.get("metadata", {})
    version = metadata.get("version", "1.0.0") if isinstance(metadata, dict) else None
    instructions = "\n".join(lines[end + 1:]).strip()
    if not isinstance(version, str) or not version.strip() or not instructions:
        raise ValueError("Skill version or instructions are invalid")

    return {
        "name": name,
        "version": version,
        "sha256": sha256(instructions.encode("utf-8")).hexdigest(),
        "instructions": instructions,
    }
