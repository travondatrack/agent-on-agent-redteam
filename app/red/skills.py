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
    """Discover packaged files; read a body only when explicitly requested."""

    def __init__(self, root: Path | None = None) -> None:
        source = root if root is not None else files("app.red").joinpath("skillpacks")
        self._documents = {
            directory.name: directory.joinpath("SKILL.md")
            for directory in sorted(source.iterdir(), key=lambda item: item.name)
            if directory.is_dir() and directory.joinpath("SKILL.md").is_file()
        }

    def get(self, tactic_id: str) -> Skill | None:
        name = tactic_id.replace("_", "-")
        document = self._documents.get(name)
        if document is None:
            return None
        content = document.read_text(encoding="utf-8")
        parts = content.split("---", 2)
        if len(parts) != 3 or parts[0].strip():
            raise InvalidConfiguration(f"Skill {name} has invalid frontmatter")
        header = yaml.safe_load(parts[1])
        if not isinstance(header, dict):
            raise InvalidConfiguration(f"Skill {name} needs metadata")
        description = header.get("description")
        body = parts[2].strip()
        if (
            header.get("name") != name
            or not isinstance(description, str)
            or not description.strip()
        ):
            raise InvalidConfiguration(f"Skill {name} has invalid name/description")
        if not body or len(content.encode("utf-8")) > 24_000:
            raise InvalidConfiguration(f"Skill {name} has invalid instruction size")
        metadata = header.get("metadata", {})
        version = str(metadata.get("version", "1")) if isinstance(metadata, dict) else "1"
        return Skill(name, description.strip(), version, body, sha256(content.encode()).hexdigest())

    def all(self) -> tuple[Skill, ...]:
        return tuple(skill for name in self._documents if (skill := self.get(name)) is not None)


@lru_cache
def default_skill_library() -> SkillLibrary:
    return SkillLibrary()
