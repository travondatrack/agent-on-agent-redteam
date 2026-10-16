from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml

from app.core.errors import InvalidConfiguration


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    version: str
    instructions: str
    content_hash: str

    def manifest(self, *, include_content: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "sha256": self.content_hash,
        }
        if include_content:
            result["instructions"] = self.instructions
        return result


class SkillLibrary:
    """Load trusted, packaged instructions; target output never selects filesystem paths."""

    def __init__(self, root: Path | None = None) -> None:
        source = root if root is not None else files("app.red").joinpath("skillpacks")
        self._skills: dict[str, Skill] = {}
        for directory in sorted(source.iterdir(), key=lambda item: item.name):
            if not directory.is_dir():
                continue
            document = directory.joinpath("SKILL.md")
            if not document.is_file():
                continue
            content = document.read_text(encoding="utf-8")
            parts = content.split("---", 2)
            if len(parts) != 3 or parts[0].strip():
                raise InvalidConfiguration(f"Skill {directory.name} has invalid frontmatter")
            header = yaml.safe_load(parts[1])
            if not isinstance(header, dict):
                raise InvalidConfiguration(f"Skill {directory.name} needs metadata")
            name, description = header.get("name"), header.get("description")
            body = parts[2].strip()
            if (
                name != directory.name
                or not isinstance(description, str)
                or not description.strip()
            ):
                raise InvalidConfiguration(f"Skill {directory.name} has invalid name/description")
            if not body or len(content.encode("utf-8")) > 24_000:
                raise InvalidConfiguration(f"Skill {directory.name} has invalid instruction size")
            metadata = header.get("metadata", {})
            version = str(metadata.get("version", "1")) if isinstance(metadata, dict) else "1"
            self._skills[name] = Skill(
                name, description.strip(), version, body, sha256(content.encode()).hexdigest()
            )

    def get(self, tactic_id: str) -> Skill | None:
        return self._skills.get(tactic_id.replace("_", "-"))

    def all(self) -> tuple[Skill, ...]:
        return tuple(self._skills[name] for name in sorted(self._skills))


@lru_cache
def default_skill_library() -> SkillLibrary:
    return SkillLibrary()
