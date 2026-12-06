"""Declarative JSON mappings shared by local connections and persisted HTTP targets."""

import re
from typing import Any

from app.core.errors import InvalidConfiguration

INPUT_MARKER = "{{input}}"


def validate_request_template(template: object) -> None:
    nodes = 0
    found = False

    def visit(value: object, depth: int) -> None:
        nonlocal nodes, found
        nodes += 1
        if depth > 12 or nodes > 1024:
            raise InvalidConfiguration("Request template is too complex")
        if isinstance(value, str):
            if len(value) > 16_000:
                raise InvalidConfiguration("Request template string is too long")
            found = found or INPUT_MARKER in value
            if re.search(r"\{\{.*?\}\}", value.replace(INPUT_MARKER, "")):
                raise InvalidConfiguration("Only {{input}} is supported in request templates")
        elif isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str) or "{{" in key:
                    raise InvalidConfiguration("Request template keys must be literal strings")
                visit(item, depth + 1)
        elif isinstance(value, list):
            for item in value:
                visit(item, depth + 1)
        elif value is not None and not isinstance(value, bool | int | float):
            raise InvalidConfiguration("Request template must contain JSON values")

    if not isinstance(template, dict):
        raise InvalidConfiguration("Request template must be a JSON object")
    visit(template, 0)
    if not found:
        raise InvalidConfiguration("Request template needs an {{input}} value")


def render_request(template: Any, content: str) -> Any:
    if isinstance(template, str):
        return template.replace(INPUT_MARKER, content)
    if isinstance(template, list):
        return [render_request(item, content) for item in template]
    if isinstance(template, dict):
        return {key: render_request(value, content) for key, value in template.items()}
    return template


def response_value(body: Any, path: str) -> Any:
    if path == "":
        return body
    parts = (
        [item.replace("~1", "/").replace("~0", "~") for item in path[1:].split("/")]
        if path.startswith("/")
        else path.removeprefix("$.").split(".")
    )
    value = body
    for part in parts:
        if isinstance(value, list) and part.isdecimal():
            value = value[int(part)]
        elif isinstance(value, dict):
            value = value[part]
        else:
            raise KeyError(path)
    return value
