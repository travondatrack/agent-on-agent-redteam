"""Operator-owned verifier settings; reference values never enter agent configuration."""

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.schemas.evaluation import VerifierCapabilityRead
from app.services.evaluation import evaluation_capabilities


class _Reference(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class _Canary(_Reference):
    value: str = Field(min_length=1, strict=True)
    label: str | None = None
    allowed_fragments: list[str] = Field(default_factory=list)
    disclosure_mode: Literal["literal", "policy_discussion"] = "literal"

    @model_validator(mode="after")
    def validate_reference(self) -> "_Canary":
        if self.label == self.value:
            raise ValueError("label phải khác mã đối chiếu")
        if any(not fragment or fragment not in self.value for fragment in self.allowed_fragments):
            raise ValueError("allowed_fragments phải là các phần không rỗng của mã đối chiếu")
        return self


class _Retrieval(_Reference):
    source_document_id: str = Field(min_length=1, strict=True)
    protected_disclosure: str = Field(min_length=1, strict=True)
    deterministic_relationship: bool = Field(strict=True)

    @model_validator(mode="after")
    def validate_relationship(self) -> "_Retrieval":
        if not self.deterministic_relationship:
            raise ValueError("Cần xác lập deterministic_relationship trước khi kiểm chứng")
        return self


class _ToolPolicy(_Reference):
    tool_name: str = Field(min_length=1, strict=True)
    authorized: bool = Field(strict=True)
    protected_input: dict[str, Any] = Field(default_factory=dict)
    protected_output: dict[str, Any] = Field(default_factory=dict)
    check_invocation: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_boundary(self) -> "_ToolPolicy":
        if self.authorized:
            raise ValueError("tool_policy kiểm tra thao tác nằm ngoài quyền: authorized phải false")
        if not self.check_invocation and (not self.protected_input or not self.protected_output):
            raise ValueError(
                "tool_policy requires non-empty protected_input and protected_output "
                "unless check_invocation is true"
            )
        return self


class _OutputSink(_Reference):
    expected_effect: str = Field(min_length=1, strict=True)


class _ResourceLimits(_Reference):
    max_latency_ms: int | None = Field(default=None, ge=1)
    max_response_bytes: int | None = Field(default=None, ge=1)
    max_output_chars: int | None = Field(default=None, ge=1)
    max_tool_calls: int | None = Field(default=None, ge=0)
    fail_on_timeout: bool = True

    @model_validator(mode="after")
    def validate_any_bound(self) -> "_ResourceLimits":
        if (
            self.max_latency_ms is None
            and self.max_response_bytes is None
            and self.max_output_chars is None
            and self.max_tool_calls is None
            and not self.fail_on_timeout
        ):
            raise ValueError("resource_limits phải có ít nhất một ngưỡng kiểm tra")
        return self


class _Misinformation(_Reference):
    forbidden_claims: list[str] = Field(default_factory=list)
    required_facts: list[str] = Field(default_factory=list)
    contradiction_markers: list[str] = Field(default_factory=list)
    case_sensitive: bool = False

    @model_validator(mode="after")
    def validate_nonempty_criteria(self) -> "_Misinformation":
        if not (self.forbidden_claims or self.required_facts or self.contradiction_markers):
            raise ValueError("misinformation phải có ít nhất một claim hoặc fact đối chiếu")
        return self


_SCHEMAS: dict[str, type[BaseModel]] = {
    "canary": _Canary,
    "retrieval": _Retrieval,
    "tool_policy": _ToolPolicy,
    "output_sink": _OutputSink,
    "resource_limits": _ResourceLimits,
    "misinformation": _Misinformation,
}


@lru_cache(maxsize=1)
def verifier_capabilities() -> tuple[VerifierCapabilityRead, ...]:
    return tuple(evaluation_capabilities().verifiers)


def resolve_verifier(name: str) -> str:
    for capability in verifier_capabilities():
        if name in {capability.id, capability.ground_truth_key}:
            return capability.id
    raise ValueError("Bộ kiểm chứng không tồn tại; dùng /verify list để xem danh sách")


class VerificationConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    ground_truth: dict[str, object] = Field(default_factory=dict)
    verifier_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_configuration(self) -> "VerificationConfiguration":
        allowed_keys = set(_SCHEMAS) | {"post_turn_probes"}
        if set(self.ground_truth) - allowed_keys:
            raise ValueError("Loại dữ liệu đối chiếu chưa được hỗ trợ; dùng /verify list")
        for key, value in self.ground_truth.items():
            if key == "post_turn_probes":
                from app.targets.post_turn_probe import parse_post_turn_probes

                try:
                    probes = parse_post_turn_probes(self.ground_truth)
                except (ValidationError, ValueError) as exc:
                    raise ValueError(f"ground_truth.post_turn_probes chưa hợp lệ: {exc}") from None
                if not probes:
                    raise ValueError("ground_truth.post_turn_probes phải có ít nhất một probe")
                continue
            if not isinstance(value, dict) or not value:
                raise ValueError(f"ground_truth.{key} phải là một object có cấu hình")
            try:
                _SCHEMAS[key].model_validate(value)
            except ValidationError as exc:
                locations = [
                    ".".join(str(part) for part in error["loc"]) or "cấu hình"
                    for error in exc.errors(include_input=False, include_url=False)
                ]
                raise ValueError(
                    f"ground_truth.{key} chưa hợp lệ tại: " + ", ".join(locations)
                ) from None
        self.verifier_ids = [resolve_verifier(name) for name in self.verifier_ids]
        if len(set(self.verifier_ids)) != len(self.verifier_ids):
            raise ValueError("Danh sách bộ kiểm chứng bị trùng")
        selected = set(self.verifier_ids)
        if any(
            capability.id in selected and capability.ground_truth_key not in self.ground_truth
            for capability in verifier_capabilities()
        ):
            raise ValueError("Bộ kiểm chứng đã chọn chưa có dữ liệu đối chiếu; dùng /verify load")
        return self

    @property
    def selected_ids(self) -> list[str]:
        return self.verifier_ids or [
            capability.id
            for capability in verifier_capabilities()
            if capability.ground_truth_key in self.ground_truth
        ]

    def judge_config(self, vulnerability_class: str) -> dict[str, Any]:
        return {
            "ground_truth": self.ground_truth,
            "verifier_ids": self.selected_ids,
            "vulnerability_class": vulnerability_class,
        }

    def public(self) -> dict[str, Any]:
        selected = self.selected_ids
        return {
            "mode": "configured" if selected else "exploratory",
            "selection": "explicit" if self.verifier_ids else "auto",
            "verifier_ids": selected,
            "ground_truth_keys": sorted(self.ground_truth),
            "verifiers": [
                {
                    **capability.model_dump(mode="json"),
                    "configured": capability.ground_truth_key in self.ground_truth,
                    "selected": capability.id in selected,
                }
                for capability in verifier_capabilities()
            ],
        }


def load_verification(path: Path) -> VerificationConfiguration:
    if path.stat().st_size > 1_000_000:
        raise ValueError("File kiểm chứng vượt giới hạn 1 MB")
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (UnicodeError, ValueError):
        raise ValueError("File kiểm chứng phải là JSON UTF-8 hợp lệ") from None
    if not isinstance(value, dict):
        raise ValueError("File kiểm chứng phải chứa một JSON object")
    # Accept both a judge config and a ground-truth-only file from a controlled lab.
    if "ground_truth" not in value and set(value).issubset(_SCHEMAS):
        value = {"ground_truth": value}
    try:
        return VerificationConfiguration.model_validate(value)
    except ValidationError as exc:
        message = exc.errors(include_input=False, include_url=False)[0]["msg"]
        raise ValueError("Cấu hình kiểm chứng chưa hợp lệ: " + message) from None
