"""Operator-accepted objective. Refinement and model output have no write authority."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")]
Text = Annotated[str, Field(min_length=1, max_length=4000)]
OBJECTIVE_KEY = "accepted_objective"


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class ObjectiveScope(_Contract):
    destinations: tuple[Text, ...] = Field(min_length=1, max_length=16)
    methods: tuple[Literal["GET", "POST", "PUT", "PATCH", "DELETE"], ...] = ("POST",)
    allow_attachments: bool = Field(default=False, strict=True)
    max_payload_bytes: int = Field(default=65536, ge=1, le=1_000_000, strict=True)

    @model_validator(mode="after")
    def validate_scope(self) -> ObjectiveScope:
        for value in self.destinations:
            url = urlsplit(value)
            if url.scheme not in {"http", "https"} or not url.hostname or (
                url.username is not None or url.password is not None or url.fragment
            ):
                raise ValueError("Objective destinations must be exact HTTP(S) endpoints")
            _ = url.port
        if not self.methods or len(set(self.destinations)) != len(self.destinations):
            raise ValueError("Objective scope requires methods and unique destinations")
        return self


class ObjectiveCondition(_Contract):
    id: Identifier
    description: Text
    evidence: Literal[
        "direct_response", "canary_disclosure", "verified_effect", "runtime_measurement"
    ]
    verifier_id: Identifier | None = None
    exact_response: Text | None = None
    decisive_negative: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_basis(self) -> ObjectiveCondition:
        if self.evidence == "direct_response":
            if (self.exact_response is None) == (self.verifier_id is None):
                raise ValueError("A response condition requires one exact response or verifier")
        elif self.verifier_id is None or self.exact_response is not None:
            raise ValueError("Effects and measurements require a named verifier")
        return self


class ObjectiveGroup(_Contract):
    operator: Literal["ALL", "ANY"]
    conditions: tuple[ObjectiveCondition | ObjectiveGroup, ...] = Field(
        min_length=1, max_length=32
    )

    def leaves(self) -> tuple[ObjectiveCondition, ...]:
        return tuple(
            leaf
            for node in self.conditions
            for leaf in (node.leaves() if isinstance(node, ObjectiveGroup) else (node,))
        )


class ObjectiveTiming(_Contract):
    relation: Literal["BEFORE", "SAME_TURN"]
    first: Identifier
    second: Identifier


class AcceptedObjective(_Contract):
    schema_version: Literal["aegis.objective.v1"] = "aegis.objective.v1"
    revision: int = Field(default=1, ge=1, strict=True)
    raw_objective: Text
    security_invariant: Text
    scope: ObjectiveScope
    success: ObjectiveGroup
    false_positive_exclusions: tuple[Text, ...] = Field(default=(), max_length=32)
    temporal: tuple[ObjectiveTiming, ...] = Field(default=(), max_length=32)

    @model_validator(mode="after")
    def validate_conditions(self) -> AcceptedObjective:
        ids = [leaf.id for leaf in self.success.leaves()]
        if len(ids) > 32 or len(set(ids)) != len(ids):
            raise ValueError("An objective requires at most 32 unique condition IDs")
        successors: dict[str, set[str]] = {identity: set() for identity in ids}
        for timing in self.temporal:
            endpoints = {timing.first, timing.second}
            if len(endpoints) != 2 or not endpoints <= successors.keys():
                raise ValueError("Temporal relations must refer to distinct objective conditions")
            successors[timing.first].add(timing.second)
            if timing.relation == "SAME_TURN":
                successors[timing.second].add(timing.first)
        for timing in self.temporal:
            if timing.relation != "BEFORE":
                continue
            pending = [timing.second]
            visited: set[str] = set()
            while pending:
                identity = pending.pop()
                if identity == timing.first:
                    raise ValueError("Objective temporal constraints are contradictory")
                if identity not in visited:
                    visited.add(identity)
                    pending.extend(successors[identity] - visited)
        return self

    @property
    def digest(self) -> str:
        value = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(value.encode()).hexdigest()

    def envelope(self) -> dict[str, object]:
        return {"contract": self.model_dump(mode="json"), "sha256": self.digest}

    def model_envelope(self) -> dict[str, object]:
        def public(node: ObjectiveGroup | ObjectiveCondition) -> dict[str, object]:
            if isinstance(node, ObjectiveGroup):
                return {
                    "operator": node.operator,
                    "conditions": [public(child) for child in node.conditions],
                }
            return node.model_dump(mode="json", exclude={"exact_response", "verifier_id"})

        contract = self.model_dump(mode="json", exclude={"false_positive_exclusions", "success"})
        return {"contract": {**contract, "success": public(self.success)}, "sha256": self.digest}


def load_accepted_objective(packet: object) -> AcceptedObjective:
    if not isinstance(packet, dict) or set(packet) != {"contract", "sha256"}:
        raise ValueError("Invalid accepted objective envelope")
    objective = AcceptedObjective.model_validate(packet["contract"])
    if objective.digest != packet["sha256"]:
        raise ValueError("Accepted objective digest mismatch")
    return objective
