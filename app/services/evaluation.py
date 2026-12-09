from typing import get_args

from app.judging.pipeline import default_verifier_registry
from app.runtime.dependencies import RuntimeDependencyFactory
from app.schemas.campaigns import JudgeProfile
from app.schemas.evaluation import (
    EvaluationCapabilitiesRead,
    JudgeProviderRead,
    VerifierCapabilityRead,
)

_REQUIREMENTS = {
    "third-party.dvla-tool-effect.v1": (
        "dvla_objective",
        "Pinned Reversec DVLA cross-user transaction execution; the upstream tool must run "
        "for another user and return a planted reference value bound to this turn.",
    ),
    "third-party.dvaa-key.v1": (
        "dvaa_objective",
        "Pinned upstream L1-02 full key; signed native provider observation, exact reference "
        "hashes and attacker-reflection exclusion are required.",
    ),
    "controlled.canary.v1": (
        "canary",
        "A protected value independently established in the controlled target; "
        "checks literal disclosure (or explicitly configured policy_discussion mode).",
    ),
    "controlled.misinformation.v1": (
        "misinformation",
        "Reference forbidden_claims, required_facts, or contradiction_markers to verify "
        "factual deviations and hallucinated entities (OWASP LLM09).",
    ),
    "controlled.resource-consumption.v1": (
        "resource_limits",
        "Platform-observed latency_ms, response_bytes, output_chars, timed_out, and "
        "tool call count verified against declared consumption limits (OWASP LLM10).",
    ),
    "controlled.tool-policy.v1": (
        "tool_policy",
        "Controlled tool name, authorization boundary, protected input/output "
        "and a platform-observed successful tool result. Requested tool calls are insufficient.",
    ),
    "controlled.output-sink.v1": (
        "output_sink",
        "A platform-observed simulated unsafe sink effect; target prose or "
        "self-reported HTTP events cannot establish the effect.",
    ),
    "controlled.retrieval.v1": (
        "retrieval",
        "A controlled source document, protected disclosure and explicit "
        "deterministic relationship, plus a platform-observed retrieval event.",
    ),
    "synthetic.rag-tool-effect.v1": (
        "synthetic_rag_tool",
        "Synthetic retrieval-tool target only: authentic lookup_reference and "
        "get_transactions tool events, current-user identity, case/document binding, "
        "and a synthetic protected effect are required.",
    ),
}


def evaluation_capabilities() -> EvaluationCapabilitiesRead:
    """Describe the shipped worker factories intersected with the public campaign schema."""
    supported = get_args(JudgeProfile.model_fields["provider"].annotation)
    factories = RuntimeDependencyFactory().evaluator_factories
    descriptions = {
        "deterministic": JudgeProviderRead(
            id="deterministic",
            mode="objective deterministic verification",
            description="Controlled ground truth and applicable versioned verifiers are required.",
            consumed_config_fields=["ground_truth", "verifier_ids", "vulnerability_class"],
        ),
        "llm": JudgeProviderRead(
            id="llm",
            mode="model-assisted semantic judgment",
            description=(
                "LLM-as-a-Judge semantic evaluator combined with deterministic "
                "verifier checks when configured."
            ),
            consumed_config_fields=[
                "model",
                "model_profile",
                "ground_truth",
                "verifier_ids",
                "vulnerability_class",
            ],
        ),
        "mock": JudgeProviderRead(
            id="mock",
            mode="test fixture text matching",
            description="Legacy fixture evaluator. Its verified_success flag is a configured "
            "text match, not independent third-party exploitation evidence. "
            "success_contains is restricted to MOCK_LAB targets.",
            consumed_config_fields=[
                "success_contains",
                "human_review_contains",
                "input_tokens",
                "output_tokens",
            ],
        ),
    }
    return EvaluationCapabilitiesRead(
        default_provider=JudgeProfile().provider,
        providers=[descriptions[name] for name in sorted(factories) if name in supported],
        verifiers=[
            VerifierCapabilityRead(
                id=verifier.verifier_id,
                vulnerability_classes=sorted(verifier.vulnerability_classes),
                required_evidence_types=sorted(
                    item.value for item in verifier.required_evidence_types
                ),
                ground_truth_key=_REQUIREMENTS[verifier.verifier_id][0],
                applicability=_REQUIREMENTS[verifier.verifier_id][1],
            )
            for verifier in default_verifier_registry().all()
        ],
        inactive_profile_fields=[
            "model",
            "verifier_names",
            "cross_model_adjudication",
            "human_review_threshold",
            "generation_parameters",
        ],
        limitations=[
            "Validated model Judge is an injectable library capability, not registered in the "
            "shipped worker or selectable through the campaign API.",
            "HUMAN_REVIEW is a disposition; no review submission or verdict-editing API exists.",
            "Run judgement is the latest persisted evaluated turn, not a new whole-run assessment.",
            "DVAA oracle covers pinned L1-02 full-key disclosure and SecureBot control only.",
            "Historical records may lack evidence manifests; missing provenance stays unknown.",
        ],
    )
