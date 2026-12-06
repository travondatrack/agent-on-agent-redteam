from collections.abc import Mapping
from typing import Any

from app.core.errors import InvalidConfiguration
from app.domain.enums import TargetType


def validate_fixture_evaluator_target(profile: Mapping[str, Any], target_type: TargetType) -> None:
    """Keep legacy text-match success inside fixture targets, including direct worker execution."""
    config = profile.get("config") or {}
    if (
        profile.get("provider", "mock") == "mock"
        and isinstance(config, Mapping)
        and config.get("success_contains") is not None
        and target_type != TargetType.MOCK_LAB
    ):
        raise InvalidConfiguration(
            "Mock success_contains is restricted to MOCK_LAB fixtures. "
            "Use deterministic verification with independently established ground truth for "
            "network targets."
        )
