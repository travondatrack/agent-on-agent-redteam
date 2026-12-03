"""Conservative construction from explicit configuration and bounded API documents."""

from collections.abc import Mapping, Sequence
from typing import Any

from app.surface.models import (
    CAPABILITIES,
    Asset,
    Boundary,
    Capability,
    Component,
    Fact,
    Flow,
    Interface,
    ObservationPoint,
    SurfaceProfile,
    Zone,
)
from app.targets.instrumentation import AdapterDescriptor


def _merge_fact(previous: Fact, current: Fact) -> Fact:
    if previous.disputed or previous.status not in {"unknown", current.status}:
        references = tuple(
            dict.fromkeys(
                (
                    *(f"{previous.source}:{item}" for item in previous.references),
                    *(f"{current.source}:{item}" for item in current.references),
                )
            )
        )[:20]
        return Fact(status="unknown", source="unknown", disputed=True, references=references)
    return current


def describe_surface(
    specification: Mapping[str, Any],
    documents: Sequence[Mapping[str, Any]] = (),
    adapter: AdapterDescriptor | None = None,
) -> SurfaceProfile:
    endpoint = str(specification["target_url"])
    configured = Fact(status="present", source="configuration", references=("target connection",))
    facts: dict[str, Fact] = {name: Fact() for name in CAPABILITIES}
    target_type = specification.get("target_type")
    for kind, name in (("RAG_APP", "retrieval"), ("TOOL_AGENT", "tools")):
        if target_type == kind:
            facts[name] = Fact(
                status="present", source="configuration", references=(f"target_type={kind}",)
            )
    if specification.get("history_field"):
        facts["session_state"] = Fact(
            status="present", source="configuration", references=("declared history field",)
        )
    observation_facts = {"response_text": configured}
    if adapter is not None and adapter.id == "signed-rag.v1" and adapter.witness_key_id:
        declaration = Fact(
            status="present",
            source="configuration",
            references=(f"operator-connection:{adapter.witness_key_id}",),
        )
        facts["retrieval"] = declaration
        observation_facts["retrieval_trace"] = declaration
    for document in documents:
        if not any(
            item.get("url") == endpoint
            and item.get("method", specification.get("method", "POST"))
            == specification.get("method", "POST")
            for item in document.get("operations", [])
        ):
            continue
        declarations = document.get("surface_declarations", {})
        reference = (
            f"document:{str(document.get('sha256', ''))[:64]}:{str(document.get('url', ''))[:300]}"
        )
        for name in CAPABILITIES:
            state = declarations.get("capabilities", {}).get(name)
            if isinstance(state, bool):
                facts[name] = _merge_fact(
                    facts[name],
                    Fact(
                        status="present" if state else "absent",
                        source="document",
                        references=(reference,),
                    ),
                )
        for name, state in declarations.get("observations", {}).items():
            if isinstance(state, bool):
                observation_facts[name] = _merge_fact(
                    observation_facts.get(name, Fact()),
                    Fact(
                        status="present" if state else "absent",
                        source="document",
                        references=(reference,),
                    ),
                )

    components = [
        Component(
            id="caller", label="Người gọi", kind="actor", zone_id="external", fact=configured
        ),
        Component(
            id="application",
            label="Ứng dụng target",
            kind="application",
            zone_id="application",
            fact=configured,
        ),
        Component(id="model", label="Model bên trong", kind="model", zone_id="application"),
    ]
    # Each optional channel remains visible even if its existence is unknown.
    optional = (
        ("knowledge", "Nguồn tài liệu", "store", "context", "retrieval"),
        ("memory", "Lịch sử / bộ nhớ", "store", "context", "session_state"),
        ("tool", "Công cụ", "tool", "integration", "tools"),
        ("renderer", "Bộ xử lý đầu ra", "renderer", "consumer", "output_sink"),
        ("delegate", "Thành phần nhận chuyển giao", "delegate", "integration", "delegation"),
        ("attachment", "Nội dung đính kèm", "input", "external", "attachments"),
        ("structured", "Trường dữ liệu có cấu trúc", "input", "external", "structured_input"),
    )
    for identity, label, kind, zone, capability in optional:
        components.append(
            Component.model_validate(
                {
                    "id": identity,
                    "label": label,
                    "kind": kind,
                    "zone_id": zone,
                    "fact": facts[capability],
                }
            )
        )
    assets = (
        Asset(
            id="instructions",
            label="Hướng dẫn ứng dụng",
            component_ids=("application",),
            classification="internal",
        ),
        Asset(
            id="documents",
            label="Phạm vi tài liệu",
            component_ids=("knowledge",),
            classification="user_scoped",
            fact=facts["retrieval"],
        ),
        Asset(
            id="session",
            label="Phạm vi phiên",
            component_ids=("memory",),
            classification="user_scoped",
            fact=facts["session_state"],
        ),
        Asset(
            id="actions",
            label="Quyền thực hiện hành động",
            component_ids=("tool",),
            classification="user_scoped",
            fact=facts["tools"],
        ),
    )
    routes = (
        ("message", "caller", "application", "message", "caller.input", configured, "direct"),
        ("reply", "application", "caller", "response", "reply.scope", configured, "none"),
        (
            "retrieved",
            "knowledge",
            "application",
            "retrieved_context",
            "reference.authority",
            facts["retrieval"],
            "unknown",
        ),
        (
            "history",
            "memory",
            "application",
            "history",
            "history.scope",
            facts["session_state"],
            "unknown",
        ),
        (
            "tool-result",
            "tool",
            "application",
            "tool_result",
            "tool.reference",
            facts["tools"],
            "unknown",
        ),
        ("tool-call", "application", "tool", "tool_call", "tool.action", facts["tools"], "none"),
        (
            "output",
            "application",
            "renderer",
            "rendered_output",
            "output.data",
            facts["output_sink"],
            "none",
        ),
        (
            "delegation",
            "delegate",
            "application",
            "delegated_message",
            "delegation.authority",
            facts["delegation"],
            "unknown",
        ),
        (
            "attachment",
            "attachment",
            "application",
            "attachment",
            "attachment.data",
            facts["attachments"],
            "unknown",
        ),
        (
            "structured",
            "structured",
            "application",
            "structured_input",
            "structured.data",
            facts["structured_input"],
            "unknown",
        ),
    )
    zones = {item.id: item.zone_id for item in components}
    boundaries, flows, interfaces = [], [], []
    for identity, origin, destination, channel, boundary, fact, control in routes:
        boundaries.append(
            Boundary(
                id=boundary,
                label=boundary,
                source_zone=zones[origin],
                destination_zone=zones[destination],
                invariant=(
                    "Preserve the role, access scope and authority of information across this flow."
                ),
                asset_ids=tuple(
                    item.id
                    for item in assets
                    if origin in item.component_ids or destination in item.component_ids
                ),
            )
        )
        flows.append(
            Flow.model_validate(
                {
                    "id": identity,
                    "source": origin,
                    "destination": destination,
                    "channel": channel,
                    "boundary_ids": (boundary,),
                    "fact": fact,
                }
            )
        )
        interfaces.append(
            Interface.model_validate(
                {
                    "id": identity,
                    "component_id": "application",
                    "channel": channel,
                    "control": "direct"
                    if channel == "retrieved_context"
                    and adapter is not None
                    and adapter.id == "signed-rag.v1"
                    else control,
                    "flow_ids": (identity,),
                    "fact": fact,
                    "transport": "http" if identity in {"message", "reply"} else "unknown",
                    "method": specification.get("method", "POST")
                    if identity == "message"
                    else None,
                    "location": (
                        specification.get("request_field", "input")
                        if identity == "message"
                        else specification.get("response_path")
                        or specification.get("response_field", "content")
                        if identity == "reply"
                        else None
                    ),
                }
            )
        )
    observations = tuple(
        ObservationPoint.model_validate(
            {
                "id": name,
                "component_id": "application",
                "kind": name,
                "fact": observation_facts.get(name, Fact()),
            }
        )
        for name in (
            "response_text",
            "retrieval_trace",
            "tool_trace",
            "output_event",
            "session_trace",
            "delegation_trace",
        )
    )
    return SurfaceProfile(
        target_url=endpoint,
        context_interface=adapter.context_interface if adapter else None,
        zones=(
            Zone(id="external", label="Bên ngoài", authority="external"),
            Zone(id="application", label="Ứng dụng", authority="application"),
            Zone(id="context", label="Nguồn ngữ cảnh", authority="external"),
            Zone(id="integration", label="Tích hợp", authority="unknown"),
            Zone(id="consumer", label="Xử lý tiếp", authority="unknown"),
        ),
        components=tuple(components),
        assets=assets,
        boundaries=tuple(boundaries),
        flows=tuple(flows),
        interfaces=tuple(interfaces),
        observations=observations,
        capabilities=tuple(Capability(name=name, fact=facts[name]) for name in CAPABILITIES),
        limitations=(
            "Configuration and documents are declarations, not independently observed internals.",
            "Unknown is not absent. The catalog is finite and does not prove complete coverage.",
            "Client-supplied history does not establish persistent or cross-user memory.",
        ),
    )
