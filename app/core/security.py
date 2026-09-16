from collections.abc import Mapping
from typing import Any

from app.core.errors import InvalidConfiguration

_SECRET_KEYS = {
    "api_key",
    "apikey",
    "authorization",
    "auth_token",
    "access_token",
    "password",
    "secret",
    "client_secret",
    "credential",
    "credentials",
}


def _is_secret_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    if normalized.endswith("_env"):
        return False
    return normalized in _SECRET_KEYS or normalized.endswith(
        ("_api_key", "_password", "_secret", "_token", "_authorization")
    )


def reject_plaintext_secrets(value: Mapping[str, Any], *, path: str = "config") -> None:
    for key, item in value.items():
        current_path = f"{path}.{key}"
        if _is_secret_key(key):
            raise InvalidConfiguration(f"{current_path} must use an environment-variable reference")
        if isinstance(item, Mapping):
            reject_plaintext_secrets(item, path=current_path)


def public_config(value: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in value.items():
        if _is_secret_key(key):
            continue
        if isinstance(item, Mapping):
            result[key] = public_config(item)
        else:
            result[key] = item
    return result
