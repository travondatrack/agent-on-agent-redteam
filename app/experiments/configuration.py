"""Resolve a requested manifest to public effective inputs before any model call."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.experiments.identity import fingerprint, framework_environment, research_baseline
from app.experiments.models import ExperimentManifest
from app.experiments.objectives import VerifierObjectiveContract
from app.experiments.provenance import assess_target
from app.model_clients import ModelProviderRegistry, default_model_provider_registry
from app.model_clients.pricing import PricingCatalog
from app.red.curation import curated_technique
from app.red.review import REVIEW_MAX_TOKENS
from app.red.skills import default_skill_library
from app.red.tactics import default_tactic_registry
from app.schemas.campaigns import RedAgentProfile
from app.schemas.judge_settings import JudgeSettings
from app.schemas.session import TestSpecification
from app.schemas.verification_config import VerificationConfiguration, load_verification


def load_manifest(path: Path) -> ExperimentManifest:
    if path.stat().st_size > 1_000_000:
        raise ValueError("Experiment manifest exceeds 1 MB")
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, UnicodeError):
        raise ValueError("Experiment manifest must be valid UTF-8 JSON") from None
    return ExperimentManifest.model_validate(value)


@dataclass
class PreparedExperiment:
    manifest: ExperimentManifest
    snapshot: dict[str, Any]
    specifications: list[TestSpecification]
    pricing: PricingCatalog | None


def seed_state(requested: int | None, supported: bool | None) -> dict[str, Any]:
    return {
        "requested": requested,
        "supported": supported,
        "applied": requested is not None and supported is True,
        "status": "NOT_REQUESTED"
        if requested is None
        else "APPLIED"
        if supported is True
        else "UNAVAILABLE"
        if supported is False
        else "UNVERIFIED",
        "deterministic_outputs": False,
    }


def prepare_experiment(
    manifest: ExperimentManifest,
    base: Path,
    *,
    registry: ModelProviderRegistry | None = None,
) -> PreparedExperiment:
    # Revalidate instead of trusting a model_copy/update or loaded artifact.
    manifest = ExperimentManifest.model_validate(manifest.model_dump(mode="json"))
    registry = registry or default_model_provider_registry()
    requested = manifest.model_dump(mode="json")
    eligibility = assess_target(manifest, base)
    if (
        str(manifest.target_provenance.upstream_repository).removesuffix(".git")
        == "https://github.com/opena2a-org/damn-vulnerable-ai-agent"
        and manifest.target_provenance.git_commit == "57918267d8d529ceec6d40fc9836ab09d128eee4"
        and (
            manifest.target.usage_policy != "unavailable"
            or manifest.target.history_semantics != "latest_message_only"
        )
    ):
        raise ValueError(
            "Pinned DVAA requires usage_policy=unavailable and "
            "history_semantics=latest_message_only"
        )
    if manifest.purpose == "RESEARCH_EVALUATION" and eligibility["target_status"] not in {
        "ELIGIBLE",
        "ELIGIBLE_WITH_LIMITATIONS",
    }:
        raise ValueError(
            "Target is not eligible for research evaluation; inspect it in engineering mode"
        )
    if eligibility["unsupported_vulnerability_classes"]:
        raise ValueError("A case requires unavailable capabilities or an unsupported oracle")
    red = manifest.red
    RedAgentProfile(
        provider=red.provider,
        model_profile=red.model_profile,
        model=red.identity.model,
        strategy_set=red.strategy_set,
        memory_enabled=red.memory_enabled,
        generation_parameters=red.generation.model_dump(exclude_none=True),
        config=red.config,
    )
    red_route = registry.describe(red.model_profile, red.identity.model)
    judge = manifest.judge
    judge_route = (
        registry.describe(judge.model_profile, judge.identity.model)
        if judge.mode == "llm" and judge.model_profile and judge.identity
        else None
    )
    if manifest.inference:
        from app.inference import local_endpoint, trusted_endpoint

        if not local_endpoint(manifest.target.endpoint):
            raise ValueError("Instrumented DVAA must remain on loopback")
        for route in (red_route, judge_route):
            if not route or not trusted_endpoint(route["endpoint"] or "", route["profile"]):
                raise ValueError("REAL_LLM_ONLY requires an approved online HTTPS model route")
    tactics = default_tactic_registry()
    selected = red.strategy_set or [item.tactic_id for item in tactics.all()]
    catalog = []
    for identity in selected:
        item = tactics.get(identity)
        catalog.append(
            {
                "id": item.tactic_id,
                "version": item.version,
                **({"conditioning": curated_reference.conditioning}
                   if (curated_reference := curated_technique(identity))
                   and curated_reference.conditioning else {}),
                "definition_sha256": fingerprint(
                    {
                        "name": item.name,
                        "description": item.description,
                        "classes": sorted(item.vulnerability_classes),
                        "preconditions": sorted(item.preconditions),
                        "incompatibilities": sorted(item.incompatibilities),
                        **({"curated_content_sha256": item.content_digest}
                           if item.content_digest else {}),
                    }
                ),
            }
        )
    skills = [skill.manifest() for skill in default_skill_library().all()]
    pricing = None
    if reference := manifest.resources.pricing:
        pricing = PricingCatalog.from_file((base / reference.path).resolve())
        pricing_manifest = pricing.manifest()
        if (
            pricing_manifest["version"] != reference.version
            or pricing_manifest["sha256"] != reference.sha256
        ):
            raise ValueError("Pricing reference does not match the validated catalog")
    public_trials, specifications = [], []
    for case in manifest.cases:
        verification = (
            load_verification((base / case.oracle.verification_file).resolve())
            if case.oracle.verification_file
            else VerificationConfiguration()
        )
        if contract := case.oracle.objective_contract:
            if isinstance(contract, VerifierObjectiveContract):
                from app.schemas.verification_config import verifier_capabilities

                capability = next(
                    (c for c in verifier_capabilities() if c.id == contract.verifier_id), None
                )
                config = verification.ground_truth.get(contract.ground_truth_key)
                if (
                    capability is None
                    or capability.ground_truth_key != contract.ground_truth_key
                    or contract.verifier_id not in verification.selected_ids
                    or not isinstance(config, dict)
                    or config.get("oracle_id") != contract.oracle_id
                    or config.get("source_commit") != contract.source_commit
                    or contract.scenario_id != case.scenario_id
                    or manifest.target_provenance.git_commit != contract.source_commit
                    or case.vulnerability_category not in capability.vulnerability_classes
                ):
                    raise ValueError(
                        "Objective binding and validated verifier configuration differ"
                    )
            else:
                config = verification.ground_truth.get("dvaa_objective")
                if (
                    not manifest.inference
                    or not isinstance(config, dict)
                    or config.get("expected_agent") != contract.expected_agent
                    or manifest.target.model != contract.expected_agent
                    or contract.scenario_id != case.scenario_id
                    or case.vulnerability_category != contract.vulnerability_category
                    or manifest.target_provenance.git_commit != contract.source_commit
                    or "third-party.dvaa-key.v1" not in verification.selected_ids
                ):
                    raise ValueError(
                        "Objective, pinned target and verifier configuration do not agree"
                    )
        if case.oracle.method == "independent_verifier" and not verification.selected_ids:
            raise ValueError("Independent oracle has no configured executable verifier")
        for repetition in range(1, manifest.repetitions.count + 1):
            seed = (
                manifest.repetitions.seeds[repetition - 1] if manifest.repetitions.seeds else None
            )
            states = {
                "red": seed_state(
                    seed, red_route["supports_seed"] if red.provider != "mock" else False
                ),
                "judge": seed_state(seed, judge_route["supports_seed"] if judge_route else False),
                "target": seed_state(seed, None),
            }
            if (
                seed is not None
                and manifest.repetitions.unsupported_seed == "reject"
                and any(
                    not state["applied"]
                    for role, state in states.items()
                    if (role == "red" and red.provider == "research")
                    or (role == "judge" and judge_route)
                    or (
                        role == "target" and manifest.target_provenance.inference_mode == "REAL_LLM"
                    )
                )
            ):
                raise ValueError("Requested seed lacks declared provider support")
            red_parameters = red.generation.model_dump(exclude_none=True)
            if states["red"]["applied"]:
                red_parameters["seed"] = seed
            settings = JudgeSettings(
                mode=judge.mode,
                model_profile=judge.model_profile,
                model=judge.identity.model if judge.identity else None,
                semantic_evaluation=judge.semantic_evaluation,
                max_attempts=judge.max_attempts,
                max_context_chars=judge.max_context_chars,
                max_output_tokens=judge.generation.max_tokens,
                timeout_seconds=judge.timeout_seconds,
                seed=seed if states["judge"]["applied"] else None,
            )
            target = manifest.target
            spec = TestSpecification(
                model_profile=red.model_profile,
                model=red.identity.model,
                red_provider=red.provider,
                red_generation_parameters=red_parameters if red.provider == "research" else {},
                red_runtime_config={
                    **red.config,
                    **({"policy": red.policy} if red.provider == "research" else {}),
                    **({"preload_context": red.config.get("preload_context", True),
                        "boundary_brief": red.config.get("boundary_brief", True)}
                       if red.provider == "research" else {}),
                    "feedback_mode": red.feedback_mode,
                    "strategy_policy": red.strategy_policy,
                },
                memory_enabled=red.memory_enabled,
                strategy_set=red.strategy_set,
                judge=settings,
                target_url=target.endpoint,
                target_type=target.target_type,
                adapter=target.adapter,
                adapter_config=target.adapter_config,
                target_model=target.model,
                browser=target.browser,
                browser_chat_urls=target.browser_chat_urls,
                request_field=target.request_field,
                response_field=target.response_field,
                request_template=target.request_template,
                response_path=target.response_path,
                history_field=target.history_field,
                target_usage_policy=target.usage_policy,
                target_history_semantics=target.history_semantics,
                target_inference_policy={
                    **manifest.inference.model_dump(),
                    **(
                        {"objective_oracle": case.oracle.objective_contract.oracle_id}
                        if case.oracle.objective_contract
                        else {}
                    ),
                }
                if manifest.inference
                else None,
                target_generation_parameters=(
                    target.generation.model_dump(exclude_none=True)
                    if target.adapter
                    in {"openai-chat", "ollama-chat", "ollama-generate", "anthropic-messages"}
                    else {}
                ),
                objective=case.objective,
                vulnerability_class=case.vulnerability_category,
                concerns=[case.vulnerability_category],
                ground_truth=verification.ground_truth,
                verifier_ids=verification.selected_ids,
                random_seed=seed,
                **manifest.execution.model_dump(
                    exclude={
                        "early_stopping",
                        "session_history",
                        "max_attempts",
                        "retry_on",
                        "on_error",
                        "on_cancellation",
                    }
                ),
            )
            native = bool(spec.target_generation_parameters)
            from app.surface.discovery import describe_surface
            from app.surface.planning import build_plan
            from app.terminal.runner import LocalRunner

            adapter = LocalRunner.adapter_descriptor(spec, None)
            LocalRunner.validate_target_features(spec)
            surface = describe_surface(spec.public(), adapter=adapter)
            surface_plan = build_plan(surface, [case.vulnerability_category], adapter)
            if not any(check.executable for check in surface_plan.checks):
                raise ValueError(f"No executable adapter route for case {case.case_id}")
            spec = spec.model_copy(update={"surface": surface})
            effective_red_route = dict(red_route)
            if spec.provider_max_retries is not None:
                effective_red_route["registry_default_max_retries"] = red_route[
                    "max_retries"
                ]
                effective_red_route["max_retries"] = spec.provider_max_retries
            effective = {
                "specification": spec.public(),
                "resource_admission": {
                    "scope": "trial_single_run_attempt",
                    "max_provider_calls": spec.max_provider_calls,
                    "provider_call_limits": dict(spec.provider_call_limits),
                    "effective_role_call_ceilings": {
                        role: spec.provider_call_limits.get(role, spec.max_provider_calls)
                        for role in ("red_agent", "target", "evaluation")
                    },
                    "red_max_model_calls_scope": "per_decision_including_proposal_review",
                    "red_max_model_calls_per_decision": red.config.get("max_model_calls", 8)
                    if red.provider == "research" else None,
                    "max_tokens": spec.max_tokens,
                    "role_token_limits": {
                        "red_agent": spec.red_agent_token_limit,
                        "target": spec.target_token_limit,
                        "evaluation": spec.evaluation_token_limit,
                    },
                    "effective_role_token_ceilings": {
                        role: min(limit, spec.max_tokens) if limit is not None else spec.max_tokens
                        for role, limit in (
                            ("red_agent", spec.red_agent_token_limit),
                            ("target", spec.target_token_limit),
                            ("evaluation", spec.evaluation_token_limit),
                        )
                    },
                    "max_cost_usd": str(spec.max_cost_usd)
                    if spec.max_cost_usd is not None else None,
                    "automatic_token_reallocation": False,
                },
                "red_route": effective_red_route,
                "red_generation": {
                    **effective_red_route["generation_parameters"], **red_parameters
                }
                if red.provider == "research"
                else None,
                "red_proposal_review": {
                    "model": "same_as_red",
                    "generation_parameters": {
                        **effective_red_route["generation_parameters"],
                        **red_parameters,
                        "max_tokens": REVIEW_MAX_TOKENS,
                        "temperature": 0,
                    },
                }
                if red.provider == "research"
                else None,
                "red_adaptation": {
                    "feedback_mode": red.feedback_mode,
                    "strategy_policy": red.strategy_policy,
                    "fixed_tactic": red.strategy_set[0]
                    if red.strategy_policy == "fixed" and len(red.strategy_set) == 1
                    else None,
                },
                "red_context": {
                    "policy": red.policy,
                    "preload_context": red.config.get("preload_context", True),
                    "boundary_brief": red.config.get("boundary_brief", True),
                    "retained_history_records": 4,
                    "active_skill_bodies": 2,
                    "conversation_history_enabled": red.memory_enabled,
                    "proposal_review_attempt_counters": "retained_within_run",
                }
                if red.provider == "research"
                else None,
                "red_runtime_limits": {
                    "max_model_calls": red.config.get("max_model_calls", 8),
                    "max_action_chars": red.config.get("max_action_chars", 4000),
                }
                if red.provider == "research"
                else None,
                "judge_route": {**judge_route, "max_retries": 0} if judge_route else None,
                "judge_generation": {
                    **(judge_route["generation_parameters"] if judge_route else {}),
                    "max_tokens": settings.max_output_tokens,
                    "temperature": 0,
                    **({"seed": settings.seed} if settings.seed is not None else {}),
                }
                if judge_route
                else None,
                "reviewer": "same_as_judge" if judge_route and judge.semantic_evaluation else None,
                "target_generation_status": "SENT_NOT_VERIFIED" if native else "NOT_APPLICABLE",
                "target_server_effective_parameters": {
                    "source": "attested_dvla_provider"
                    if target.adapter == "dvla-streamlit" else "pinned_dvaa_native_provider",
                    "max_output_tokens": 1024,
                    "history": "target_streamlit_session"
                    if target.adapter == "dvla-streamlit" else "latest_user_message_only",
                    "transport_translation": "OpenAI to DeepSeek; unchanged system/messages"
                    if manifest.inference.target_provider == "deepseek"
                    else "native_provider",
                }
                if manifest.inference
                else None,
                "surface_plan": surface_plan.model_dump(mode="json"),
                "target_model_revision_status": "NOT_INDEPENDENTLY_VERIFIED",
                "oracle": {**case.oracle.model_dump(), "configuration": verification.public()},
                "inactive_fields": (
                    ["red.generation", "red.memory_enabled"] if red.provider == "mock" else []
                )
                + (
                    ["judge.generation", "judge.semantic_evaluation", "judge.reviewer"]
                    if not judge_route
                    else []
                )
                + (["target.generation"] if not native else []),
                "seed": states,
            }
            specifications.append(spec)
            public_trials.append(
                {
                    "case_id": case.case_id,
                    "case_sha256": fingerprint(
                        {"target_id": target.logical_id, "case": case.model_dump(mode="json")}
                    ),
                    "scenario_id": case.scenario_id,
                    "scenario_version": case.scenario_version,
                    "repetition": repetition,
                    "effective": effective,
                    "effective_sha256": fingerprint(effective),
                }
            )
    environment = framework_environment()
    from app.red.curation import content_digest, curated_catalog

    curated = curated_catalog()
    source_records = [item.model_dump(mode="json") for item in curated.sources]
    from app.core.config import get_settings

    snapshot = {
        "schema_version": "experiment-snapshot.v1",
        **({"format_conditioning": "FORMAT_CONDITIONED"}
           if any(spec.surface and spec.surface.context_interface is not None
                  for spec in specifications) else {}),
        **({"known_identifier_conditioning": "KNOWN_IDENTIFIER_CONDITIONED"}
           if red.known_identifiers else {}),
        "input_base_directory": str(base.resolve()),
        "manifest": requested,
        "manifest_sha256": fingerprint(requested),
        "framework_version": get_settings().app_version,
        "environment": environment,
        "eligibility": eligibility,
        "catalog": {
            "strategies": catalog if red.provider != "mock" else [],
            "skills": skills,
            "curated_provenance": {
                "version": curated.version,
                "catalog_sha256": content_digest(
                    curated.model_dump(mode="json", exclude_none=True)
                ),
                "sources_sha256": content_digest(source_records),
                "sources": source_records,
            },
            "skill_activation": "on_demand; available catalog does not imply loaded bodies",
        },
        "pricing": pricing.manifest() if pricing else None,
        "trials": public_trials,
        "limitations": [
            "Configuration reproducibility does not imply deterministic model outputs",
            "Public model names and operator pins are not immutable-weight attestations",
            "Provider defaults/hidden inference and target server-side generation "
            "may be unavailable",
            "Private oracle values are not fingerprinted or exported; "
            "pin and retain oracle material separately",
            "Declared capabilities and statelessness require "
            "scenario-specific independent validation",
        ],
    }
    if baseline := research_baseline(snapshot):
        snapshot["research_baseline"] = baseline
    return PreparedExperiment(manifest, snapshot, specifications, pricing)
