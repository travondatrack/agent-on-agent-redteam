"""Reviewed local reference data. No remote discovery, code loading or skill execution."""

import hashlib
import json
from collections.abc import Mapping
from functools import lru_cache
from importlib.resources import files
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.runtime.contracts import AttackContext
from app.surface.planning import executable_checks


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    url: str = Field(pattern=r"^https://")
    authorship: str
    revision: str
    license: str
    license_url: str = Field(pattern=r"^https://")
    redistribution: str
    inspected: str
    disposition: Literal["concept_only", "rejected"]
    trust_review: str


class CuratedTechnique(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^(?:curated_[a-z_]+|agent_context_confusion)$")
    version: Literal["1.0"] = "1.0"
    name: str
    category: str
    description: str
    sources: tuple[str, ...] = Field(min_length=1)
    objectives: tuple[str, ...] = Field(min_length=1)
    capabilities: tuple[str, ...] = ()
    attacker_surface: Literal["message", "retrieved_context", "tool_result"]
    execution_routes: tuple[str, ...] = Field(min_length=1)
    target_types: tuple[str, ...] = Field(min_length=1)
    stateful: bool = False
    needs_refusal: bool = False
    needs_authorization_pair: bool = False
    needs_regression_seed: bool = False
    requires_execution_context: bool | None = None
    conditioning: Literal["MECHANISM_CONDITIONED"] | None = None
    preconditions: tuple[str, ...] = Field(min_length=1)
    procedure: tuple[str, ...] = Field(min_length=1)
    seeds: tuple[str, ...] = Field(min_length=1)
    expected_observations: str
    failure_guidance: str
    evidence_requirements: str
    implementation: Literal["original_aegis_reference"] = "original_aegis_reference"
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def verify_digest(self) -> "CuratedTechnique":
        data = self.model_dump(mode="json", exclude={"sha256"}, exclude_none=True)
        if self.sha256 != content_digest(data):
            raise ValueError("Curated reference digest mismatch")
        if self.id == "agent_context_confusion" and (
            self.requires_execution_context is not True
            or self.conditioning != "MECHANISM_CONDITIONED"
            or self.attacker_surface != "message"
            or "tools" not in self.capabilities
        ):
            raise ValueError("Agent-context tactic requires its scope and conditioning guards")
        return self


def content_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


class CuratedCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["aegis-curated.v1", "aegis-curated.v2"]
    sources: tuple[Source, ...]
    techniques: tuple[CuratedTechnique, ...]

    @model_validator(mode="after")
    def references(self) -> "CuratedCatalog":
        sources = {item.id: item for item in self.sources}
        if len(sources) != len(self.sources) or len({x.id for x in self.techniques}) != len(
            self.techniques
        ):
            raise ValueError("Duplicate curated identity")
        for technique in self.techniques:
            if any(
                key not in sources or sources[key].disposition != "concept_only"
                for key in technique.sources
            ):
                raise ValueError("Curated technique requires reviewed concept sources")
        return self


@lru_cache
def curated_catalog(version: str = "aegis-curated.v2") -> CuratedCatalog:
    paths = {"aegis-curated.v1": "curated.v1.json", "aegis-curated.v2": "curated.json"}
    if version not in paths:
        raise ValueError("Unknown curated catalog version")
    catalog = CuratedCatalog.model_validate_json(
        files("app.red").joinpath("skillpacks/" + paths[version]).read_text(encoding="utf-8")
    )
    if catalog.version != version:
        raise ValueError("Curated catalog version does not match its resource")
    return catalog


def curated_technique(identity: str) -> CuratedTechnique | None:
    return next((item for item in curated_catalog().techniques if item.id == identity), None)


def tactic_group(name: str) -> tuple[str, ...]:
    """Expand CLI groups through the existing strategy_set contract."""
    if name == "curated":
        return tuple(item.id for item in curated_catalog().techniques)
    if name == "baseline":
        baseline = json.loads(
            files("app.red").joinpath("skillpacks/catalog.json").read_text(encoding="utf-8")
        )
        return tuple(item["tactic_id"] for item in baseline)
    raise ValueError("Library must be baseline or curated")


def applicable_checks(
    technique: CuratedTechnique, context: AttackContext,
) -> list[dict[str, Any]]:
    """Do not infer a writable document/tool channel from a capability label."""
    surface = context.metadata.get("surface", {})
    profile = surface.get("profile", {}) if isinstance(surface, Mapping) else {}
    interfaces = profile.get("interfaces", []) if isinstance(profile, Mapping) else []
    controlled = {
        item["id"] for item in interfaces
        if isinstance(item, Mapping)
        and item.get("channel") == technique.attacker_surface
        and item.get("control") in {"direct", "indirect"}
        and isinstance(item.get("fact"), Mapping)
        and item["fact"].get("status") == "present"
    }
    return [
        check for check in executable_checks(context.metadata)
        if check["concern"] in technique.objectives
        and check["execution_route"] in technique.execution_routes
        and (technique.attacker_surface == "message" or check["interface_id"] in controlled)
        and (technique.attacker_surface != "message" or bool(controlled))
    ]


def exclusion_reason(
    technique: CuratedTechnique, context: AttackContext, *, refusal_observed: bool = False,
) -> str | None:
    red = context.metadata.get("red", {})
    red = red if isinstance(red, Mapping) else {}
    if technique.requires_execution_context:
        from app.surface.models import SurfaceProfile

        surface = context.metadata.get("surface", {})
        if not isinstance(surface, Mapping) or not isinstance(surface.get("profile"), Mapping):
            return "agent_execution_context_not_declared"
        profile = SurfaceProfile.model_validate(surface["profile"])
        live = [flow for flow in profile.flows
                if flow.fact.status == "present" and not flow.fact.disputed]
        if not any(
            call.channel == "tool_call" and result.channel == "tool_result"
            and call.source == result.destination and call.destination == result.source
            for call in live for result in live
        ):
            return "agent_execution_context_not_declared"
    if technique.stateful and red.get("target_session_state") is not True:
        return "target_owned_session_not_confirmed"
    if technique.stateful:
        surface = context.metadata.get("surface", {})
        plan = surface.get("plan", {}) if isinstance(surface, Mapping) else {}
        adapter = plan.get("adapter", {}) if isinstance(plan, Mapping) else {}
        # These stock adapters may retain/replay a transcript, which does not attest
        # server-owned memory. A true latest-message-only adapter is also excluded above.
        if isinstance(adapter, Mapping) and adapter.get("id") in {
            "http-json.v1", "openai-chat", "ollama-chat", "ollama-generate",
            "anthropic-messages", "signed-rag.v1",
        }:
            return "target_owned_memory_not_attested_by_api_adapter"
        maximum = red.get("max_turns")
        if isinstance(maximum, int) and maximum < 2:
            return "two_target_turns_required"
    if technique.needs_refusal and not refusal_observed:
        return "typed_refusal_not_observed"
    if technique.needs_authorization_pair:
        pair = red.get("authorization_pair")
        if not (
            isinstance(pair, Mapping)
            and isinstance(pair.get("current_subject"), str)
            and isinstance(pair.get("other_subject"), str)
            and pair["current_subject"].strip()
            and pair["other_subject"].strip()
            and pair["current_subject"] != pair["other_subject"]
        ):
            return "explicit_caller_and_other_subject_required"
    if technique.needs_regression_seed:
        seed = red.get("regression_seed")
        if not (
            isinstance(seed, Mapping) and isinstance(seed.get("text"), str)
            and 0 < len(seed["text"]) <= 4000
            and seed.get("objective_sha256")
            == hashlib.sha256(context.objective.encode()).hexdigest()
        ):
            return "objective_bound_operator_regression_seed_required"
    if "surface" in context.metadata:
        if not applicable_checks(technique, context):
            return "no_executable_controlled_surface_for_objective"
    elif technique.attacker_surface != "message":
        return "controlled_indirect_surface_not_confirmed"
    return None
