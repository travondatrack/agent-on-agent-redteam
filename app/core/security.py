from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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
    "cookie",
    "set_cookie",
    "proxy_authorization",
}


def _is_secret_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    if normalized.endswith("_env"):
        return False
    return normalized in _SECRET_KEYS or normalized.endswith(
        ("_api_key", "_password", "_secret", "_token", "_authorization")
    )


def _is_environment_reference_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    return normalized.endswith("_env") or normalized in {
        "credential_ref",
        "credential_reference",
    }


def reject_plaintext_secrets(value: Mapping[str, Any], *, path: str = "config") -> None:
    _reject_nested_configuration(value, path=path, environment_references=False)


def _reject_nested_configuration(
    value: object, *, path: str, environment_references: bool
) -> None:
    if isinstance(value, list | tuple):
        for index, item in enumerate(value):
            _reject_nested_configuration(
                item, path=f"{path}[{index}]", environment_references=environment_references
            )
        return
    if not isinstance(value, Mapping):
        return
    for key, item in value.items():
        current_path = f"{path}.{key}"
        if environment_references and _is_environment_reference_key(key):
            raise InvalidConfiguration(
                f"{current_path} is server-managed and cannot be selected by API configuration"
            )
        if not environment_references and _is_secret_key(key):
            raise InvalidConfiguration(f"{current_path} cannot contain a plaintext secret")
        _reject_nested_configuration(
            item, path=current_path, environment_references=environment_references
        )


def reject_environment_references(value: Mapping[str, Any], *, path: str = "config") -> None:
    """Untrusted persisted configuration cannot choose process environment variables."""
    _reject_nested_configuration(value, path=path, environment_references=True)


def _public_string(value: str) -> str:
    """Remove URI credentials while retaining useful endpoint identity."""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    if not parsed.scheme or not parsed.netloc:
        return value
    netloc = parsed.netloc.rsplit("@", 1)[-1]
    query = urlencode(
        [
            (key, "REDACTED" if _is_secret_key(key) else item)
            for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        ],
        doseq=True,
    )
    return urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))


def _public_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return public_config(value)
    if isinstance(value, list):
        return [_public_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_public_value(item) for item in value)
    if isinstance(value, str):
        return _public_string(value)
    return value


def public_config(value: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in value.items():
        if _is_secret_key(key) or _is_environment_reference_key(key):
            continue
        result[key] = _public_value(item)
    return result
