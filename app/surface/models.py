"""A data-flow model. Declarations describe knowledge, never grant execution rights."""

import hashlib
import json
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

Identity = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]{0,79}$")]
Label = Annotated[str, Field(min_length=1, max_length=500, pattern=r"^[^\x00-\x1f\x7f-\x9f]+$")]
CapabilityName = Literal[
    "retrieval",
    "tools",
    "output_sink",
    "session_state",
    "structured_input",
    "delegation",
    "attachments",
]
Channel = Literal[
    "message",
    "response",
    "retrieved_context",
    "history",
    "tool_result",
    "tool_call",
    "rendered_output",
    "delegated_message",
    "attachment",
    "structured_input",
]
ObservationKind = Literal[
    "response_text",
    "retrieval_trace",
    "tool_trace",
    "output_event",
    "session_trace",
    "delegation_trace",
]
CAPABILITIES: tuple[CapabilityName, ...] = (
    "retrieval",
    "tools",
    "output_sink",
    "session_state",
    "structured_input",
    "delegation",
    "attachments",
)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Fact(Model):
    status: Literal["present", "absent", "unknown"] = "unknown"
    source: Literal["configuration", "user", "document", "observation", "unknown"] = "unknown"
    references: tuple[Label, ...] = Field(default=(), max_length=20)
    disputed: bool = False

    @model_validator(mode="after")
    def provenance_required(self) -> Self:
        if self.status != "unknown" and (self.source == "unknown" or not self.references):
            raise ValueError("A present/absent declaration needs its source and references")
        if self.disputed and (self.status != "unknown" or len(self.references) < 2):
            raise ValueError("Conflicting declarations must remain unknown with both references")
        return self


class Zone(Model):
    id: Identity
    label: Label
    authority: Literal["external", "application", "unknown"] = "unknown"


class Component(Model):
    id: Identity
    label: Label
    kind: Literal[
        "actor",
        "application",
        "model",
        "store",
        "retriever",
        "tool",
        "renderer",
        "delegate",
        "input",
    ]
    zone_id: Identity
    fact: Fact = Field(default_factory=Fact)


class Asset(Model):
    id: Identity
    label: Label
    component_ids: tuple[Identity, ...] = Field(min_length=1, max_length=30)
    classification: Literal["public", "user_scoped", "internal", "unknown"] = "unknown"
    fact: Fact = Field(default_factory=Fact)


class Boundary(Model):
    id: Identity
    label: Label
    source_zone: Identity
    destination_zone: Identity
    invariant: Label
    asset_ids: tuple[Identity, ...] = ()


class Flow(Model):
    id: Identity
    source: Identity
    destination: Identity
    channel: Channel
    boundary_ids: tuple[Identity, ...] = ()
    fact: Fact = Field(default_factory=Fact)


class Interface(Model):
    id: Identity
    component_id: Identity
    channel: Channel
    control: Literal["direct", "indirect", "none", "unknown"] = "unknown"
    transport: Literal["http", "internal", "unknown"] = "unknown"
    method: Literal["POST", "PUT", "PATCH"] | None = None
    location: str | None = Field(default=None, max_length=1000)
    flow_ids: tuple[Identity, ...] = Field(min_length=1, max_length=20)
    fact: Fact = Field(default_factory=Fact)


class ObservationPoint(Model):
    id: Identity
    component_id: Identity
    kind: ObservationKind
    fact: Fact = Field(default_factory=Fact)


class Capability(Model):
    name: CapabilityName
    fact: Fact = Field(default_factory=Fact)


class ToolParameter(Model):
    """One public input parameter of a declared tool, source-derived."""

    name: str = Field(min_length=1, max_length=200)
    type: Literal["str", "int", "float", "bool", "object", "array"] = "str"
    required: bool = True


class ToolDeclaration(Model):
    """A read-only, trusted tool-interface fact; never an execution event."""

    name: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=2000)
    parameters: tuple[ToolParameter, ...] = Field(default=(), max_length=20)


class ContextInterface(Model):
    """Reviewed public format data from a host adapter, never an execution event."""

    steps_visible_to_model: bool = Field(strict=True)
    step_channels: tuple[Literal["tool_call", "tool_result"], ...] = Field(
        min_length=1, max_length=2
    )
    rendering: Label | None = None
    public_sources: tuple[Label, ...] = Field(min_length=1, max_length=4)
    tools: tuple[ToolDeclaration, ...] = Field(default=(), max_length=20)


class SurfaceProfile(Model):
    schema_version: Literal["llm-surface.v1"] = "llm-surface.v1"
    target_url: str = Field(min_length=1, max_length=2000)
    label: Label = "Application surface"
    scope: Literal["application-runtime"] = "application-runtime"
    zones: tuple[Zone, ...] = Field(min_length=1, max_length=50)
    components: tuple[Component, ...] = Field(min_length=1, max_length=100)
    assets: tuple[Asset, ...] = Field(default=(), max_length=100)
    boundaries: tuple[Boundary, ...] = Field(default=(), max_length=100)
    flows: tuple[Flow, ...] = Field(default=(), max_length=200)
    interfaces: tuple[Interface, ...] = Field(default=(), max_length=100)
    observations: tuple[ObservationPoint, ...] = Field(default=(), max_length=100)
    capabilities: tuple[Capability, ...] = Field(default=(), max_length=7)
    limitations: tuple[Label, ...] = Field(default=(), max_length=30)
    context_interface: ContextInterface | None = None

    @model_serializer(mode="wrap")
    def serialize_interface(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        value: dict[str, Any] = handler(self)
        if self.context_interface is None:
            value.pop("context_interface", None)
        return value

    @model_validator(mode="after")
    def validate_graph(self) -> Self:
        parsed = urlsplit(self.target_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise ValueError("Surface target must be an HTTP(S) endpoint without URI credentials")
        _ = parsed.port
        groups: dict[
            str,
            tuple[Zone | Component | Asset | Boundary | Flow | Interface | ObservationPoint, ...],
        ] = {
            "zone": self.zones,
            "component": self.components,
            "asset": self.assets,
            "boundary": self.boundaries,
            "flow": self.flows,
            "interface": self.interfaces,
            "observation": self.observations,
        }
        identities: dict[str, set[str]] = {}
        for name, items in groups.items():
            keys = [item.id for item in items]
            if len(keys) != len(set(keys)):
                raise ValueError(f"Duplicate {name} identity")
            identities[name] = set(keys)

        def require(kind: str, values: tuple[str, ...]) -> None:
            if not set(values).issubset(identities[kind]):
                raise ValueError(f"Unknown {kind} reference")

        for component in self.components:
            require("zone", (component.zone_id,))
        for asset in self.assets:
            require("component", asset.component_ids)
        for boundary in self.boundaries:
            require("zone", (boundary.source_zone, boundary.destination_zone))
            require("asset", boundary.asset_ids)
            if boundary.source_zone == boundary.destination_zone:
                raise ValueError("A boundary must connect different zones")
        by_component = {item.id: item for item in self.components}
        by_boundary = {item.id: item for item in self.boundaries}
        for flow in self.flows:
            require("component", (flow.source, flow.destination))
            require("boundary", flow.boundary_ids)
            if (
                by_component[flow.source].zone_id != by_component[flow.destination].zone_id
                and not flow.boundary_ids
            ):
                raise ValueError("A flow across zones must identify its boundary")
            for identity in flow.boundary_ids:
                boundary = by_boundary[identity]
                if (
                    by_component[flow.source].zone_id != boundary.source_zone
                    or by_component[flow.destination].zone_id != boundary.destination_zone
                ):
                    raise ValueError("Flow direction does not match its boundary")
        for interface in self.interfaces:
            require("component", (interface.component_id,))
            require("flow", interface.flow_ids)
            for identity in interface.flow_ids:
                flow = next(item for item in self.flows if item.id == identity)
                if (
                    interface.component_id not in {flow.source, flow.destination}
                    or flow.channel != interface.channel
                ):
                    raise ValueError("Interface must refer to a matching incident flow")
        for observation in self.observations:
            require("component", (observation.component_id,))
        names = [item.name for item in self.capabilities]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate capability declaration")
        return self

    def capability(self, name: CapabilityName) -> Fact:
        return next((item.fact for item in self.capabilities if item.name == name), Fact())

    def digest(self) -> str:
        value = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(value.encode()).hexdigest()
