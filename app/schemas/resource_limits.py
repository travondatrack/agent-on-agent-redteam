"""Shared validation for explicitly declared physical provider-attempt ceilings."""

from collections.abc import Mapping
from typing import Annotated, Literal

from pydantic import Field

ProviderCallLimits = dict[
    Literal["red_agent", "target", "evaluation"], Annotated[int, Field(ge=1, strict=True)]
]


def validate_provider_call_limits[Key: str](shared: int | None, limits: Mapping[Key, int]) -> None:
    if not limits:
        return
    if shared is None:
        raise ValueError("Per-role provider_call_limits require shared max_provider_calls")
    for component, limit in limits.items():
        if component not in ("red_agent", "target", "evaluation"):
            raise ValueError("Unknown provider-call budget component")
        if type(limit) is not int or not 1 <= limit <= shared:
            raise ValueError("Per-role provider-call limits must be positive and <= the shared cap")
