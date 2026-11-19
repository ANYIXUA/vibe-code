"""Load the allowlisted skills that can be selected when creating a task."""

from hashlib import sha256
from pathlib import Path

import yaml


_SKILLS_ROOT = Path(__file__).resolve().parents[1] / "skills"
_BUILTIN_SKILLS = {
    "code-explain": _SKILLS_ROOT / "code-explain" / "SKILL.md",
}
_MAX_SKILL_BYTES = 8192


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
