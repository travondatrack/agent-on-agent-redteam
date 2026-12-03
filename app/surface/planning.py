"""Bind a finite check catalog to a graph and to the current adapter's actual reach."""

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field, model_validator

from app.surface.catalog import CATALOG_VERSION, CHECKS, EXCLUSIONS, REFERENCES
from app.surface.models import Model, SurfaceProfile
from app.targets.instrumentation import AdapterDescriptor


class SurfaceCheck(Model):
    id: str
    definition_id: str
    title: str
    interface_id: str
    concern: str
    invariant: str
    flow_ids: tuple[str, ...]
    boundary_ids: tuple[str, ...]
    asset_ids: tuple[str, ...]
    required_observation: str
    applicability: Literal["applicable", "not_applicable", "unknown"]
    executable: bool
    reasons: tuple[str, ...]
    references: tuple[str, ...]
    in_scope: bool = True
    adapter_ready: bool = False
    observation_ready: bool = False
    execution_route: str = "message"
    missing_facts: tuple[str, ...] = ()
    next_steps: tuple[str, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def legacy_readiness(cls, value: Any) -> Any:
        if isinstance(value, dict):
            value = dict(value)
            reasons = value.get("reasons", [])
            value.setdefault("in_scope", "outside_selected_concern" not in reasons)
            value.setdefault("adapter_ready", "instrumented_adapter_required" not in reasons)
            value.setdefault("observation_ready", "observation_unavailable" not in reasons)
        return value


class SurfacePlan(Model):
    schema_version: Literal["surface-plan.v1"] = "surface-plan.v1"
    catalog_version: str = CATALOG_VERSION
    profile_sha256: str
    selected_concern: str
    selected_concerns: tuple[str, ...] = ()
    adapter: AdapterDescriptor = Field(default_factory=AdapterDescriptor)
    checks: tuple[SurfaceCheck, ...] = Field(max_length=1500)
    references: tuple[str, ...] = REFERENCES
    exclusions: tuple[str, ...] = EXCLUSIONS


def build_plan(
    profile: SurfaceProfile,
    concern: str | list[str] | tuple[str, ...],
    adapter: AdapterDescriptor | None = None,
) -> SurfacePlan:
    adapter = adapter or AdapterDescriptor()
    selected = (concern,) if isinstance(concern, str) else tuple(dict.fromkeys(concern))
    if not selected or not set(selected).issubset({item.concern for item in CHECKS}):
        raise ValueError("Select at least one supported check group")
    checks = []
    flows = {item.id: item for item in profile.flows}
    boundaries = {item.id: item for item in profile.boundaries}
    for definition in CHECKS:
        adapter_ready = definition.channel in adapter.channels
        observation_ready = definition.observation in adapter.observations and any(
            item.kind == definition.observation and item.fact.status == "present"
            for item in profile.observations
        )
        interfaces = [item for item in profile.interfaces if item.channel == definition.channel]
        if not interfaces:
            missing_capability = any(
                profile.capability(name).status == "absent" for name in definition.capabilities
            )
            checks.append(
                SurfaceCheck(
                    id=f"unknown:{definition.id}",
                    definition_id=definition.id,
                    title=definition.title,
                    interface_id="unknown",
                    concern=definition.concern,
                    invariant=definition.invariant,
                    flow_ids=(),
                    boundary_ids=(),
                    asset_ids=(),
                    required_observation=definition.observation,
                    applicability="not_applicable" if missing_capability else "unknown",
                    executable=False,
                    reasons=("declared_absent" if missing_capability else "surface_not_described",),
                    references=definition.references,
                    in_scope=definition.concern in selected,
                    adapter_ready=adapter_ready,
                    observation_ready=observation_ready,
                    missing_facts=(f"interface:{definition.channel}",),
                    next_steps=(
                        "Bổ sung khai báo giao diện từ tài liệu hoặc cấu hình đã xác nhận.",
                    ),
                )
            )
        for interface in interfaces:
            incident = [flows[identity] for identity in interface.flow_ids]
            linked_components = {
                identity for flow in incident for identity in (flow.source, flow.destination)
            }
            facts = [
                interface.fact,
                *(profile.capability(name) for name in definition.capabilities),
                *(flow.fact for flow in incident),
                *(
                    item.fact
                    for item in profile.components
                    if item.id in linked_components or item.id == interface.component_id
                ),
            ]
            states = {fact.status for fact in facts}
            applicability: Literal["applicable", "not_applicable", "unknown"] = (
                "not_applicable"
                if "absent" in states
                else "unknown"
                if "unknown" in states
                else "applicable"
            )
            reasons = []
            if applicability != "applicable":
                reasons.append(
                    "declared_absent" if applicability == "not_applicable" else "unknown_surface"
                )
            in_scope = definition.concern in selected
            if not in_scope:
                reasons.append("outside_selected_concern")
            if not adapter_ready:
                reasons.append("instrumented_adapter_required")
            usable_input = any(
                item.channel == "message"
                and item.control == "direct"
                and item.fact.status == "present"
                for item in profile.interfaces
            )
            if not usable_input:
                reasons.append("message_interface_unavailable")
            if not observation_ready:
                reasons.append("observation_unavailable")
            missing = tuple(
                [
                    f"capability:{name}"
                    for name in definition.capabilities
                    if profile.capability(name).status == "unknown"
                ]
                + [f"interface:{interface.id}" for _ in [0] if interface.fact.status == "unknown"]
                + [f"flow:{flow.id}" for flow in incident if flow.fact.status == "unknown"]
                + [
                    f"component:{item.id}"
                    for item in profile.components
                    if item.id in linked_components and item.fact.status == "unknown"
                ]
            )
            next_steps = []
            if not in_scope:
                next_steps.append("Mục này chưa được chọn. Dùng /groups để xem hoặc đổi phạm vi.")
            if missing:
                next_steps.append(
                    "Xác nhận các khả năng và luồng được liệt kê trong mục thiếu thông tin."
                )
            if not adapter_ready:
                next_steps.append(f"Cần adapter hỗ trợ kênh {definition.channel}.")
            if not observation_ready:
                next_steps.append(f"Cần nguồn bằng chứng {definition.observation} đã được đăng ký.")
            boundary_ids = tuple(
                sorted(
                    {
                        identity
                        for flow_id in interface.flow_ids
                        for identity in flows[flow_id].boundary_ids
                    }
                )
            )
            asset_ids = tuple(
                sorted(
                    {
                        identity
                        for boundary_id in boundary_ids
                        for identity in boundaries[boundary_id].asset_ids
                    }
                )
            )
            checks.append(
                SurfaceCheck(
                    id=f"{interface.id}:{definition.id}",
                    definition_id=definition.id,
                    title=definition.title,
                    interface_id=interface.id,
                    concern=definition.concern,
                    invariant=definition.invariant,
                    flow_ids=interface.flow_ids,
                    boundary_ids=boundary_ids,
                    asset_ids=asset_ids,
                    required_observation=definition.observation,
                    applicability=applicability,
                    executable=not reasons,
                    reasons=tuple(reasons),
                    references=definition.references,
                    in_scope=in_scope,
                    adapter_ready=adapter_ready,
                    observation_ready=observation_ready,
                    execution_route="rag_context"
                    if definition.channel == "retrieved_context"
                    else "message",
                    missing_facts=missing,
                    next_steps=tuple(next_steps),
                )
            )
    return SurfacePlan(
        profile_sha256=profile.digest(),
        selected_concern=selected[0],
        selected_concerns=selected,
        adapter=adapter,
        checks=tuple(checks),
    )


def executable_checks(metadata: Mapping[str, Any]) -> list[dict[str, Any]]:
    surface = metadata.get("surface")
    if not isinstance(surface, Mapping):
        return []
    plan = SurfacePlan.model_validate(surface["plan"])
    return [check.model_dump(mode="json") for check in plan.checks if check.executable]


def bind_check(metadata: Mapping[str, Any], identity: str | None) -> dict[str, Any] | None:
    if "surface" not in metadata:
        if identity is not None:
            raise ValueError("No surface plan is available for this check")
        return None
    choices = executable_checks(metadata)
    selected = next((item for item in choices if item["id"] == identity), None)
    if selected is None:
        raise ValueError("Select surface_check_id from executable surface_checks")
    surface = metadata["surface"]
    return {**selected, "profile_sha256": surface["plan"]["profile_sha256"]}
