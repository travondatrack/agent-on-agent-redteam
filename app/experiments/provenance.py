"""Eligibility is assessed, not accepted as an operator-supplied success claim."""

from pathlib import Path
from typing import Any

from app.experiments.identity import fingerprint, source_identity
from app.experiments.models import ExperimentManifest


def assess_target(manifest: ExperimentManifest, base: Path) -> dict[str, Any]:
    declared = manifest.target_provenance
    observed = (
        source_identity((base / declared.local_source_path).resolve())
        if declared.local_source_path
        else {"verification": "NOT_VERIFIED"}
    )
    reasons, limitations = [], []
    runtime_attestation = None
    if declared.origin != "THIRD_PARTY":
        status = "ENGINEERING_ONLY" if declared.origin == "INTERNAL_FIXTURE" else "NOT_VERIFIED"
        reasons.append("Independent third-party origin is not established")
    elif not all(
        (declared.upstream_repository, declared.publisher, declared.version, declared.git_commit)
    ):
        status = "NOT_VERIFIED"
        reasons.append("Incomplete upstream/version identity")
    elif observed.get("verification") != "LOCAL_GIT":
        status = "NOT_VERIFIED"
        reasons.append(
            "Pinned source was not locally verified; image attestations are not implemented"
        )
    else:
        expected = str(declared.upstream_repository).removesuffix(".git").rstrip("/")
        actual = str(observed.get("upstream_repository")).removesuffix(".git").rstrip("/")
        mismatch = (
            expected != actual
            or observed.get("git_commit") != declared.git_commit
            or declared.dirty is None
            or observed.get("dirty") != declared.dirty
        )
        if mismatch:
            status = "INELIGIBLE"
            reasons.append("Observed source identity does not match the declared pin")
        elif declared.dirty and not manifest.research_eligibility.allow_disclosed_modifications:
            status = "INELIGIBLE"
            reasons.append("Dirty third-party source is not approved by the declared policy")
        elif declared.dirty and not declared.integration_modifications:
            status = "INELIGIBLE"
            reasons.append("Local modifications are not disclosed")
        else:
            status = "ELIGIBLE"
    if manifest.inference and manifest.inference.verification == "trusted_transport.dvla.v1":
        from app.targets.dvla_attestation import verify

        options = manifest.target.adapter_config
        try:
            if (not declared.local_source_path
                or (base / declared.local_source_path).resolve()
                != Path(options["app_root"]).resolve()):
                raise ValueError("DVLA source declaration and executed application differ")
            runtime_attestation = verify(
                options["runtime_attestation"], options["runtime_attestation_sha256"],
                options["app_root"], options["python_executable"],
            )
        except (ValueError, OSError, KeyError):
            status = "INELIGIBLE"
            reasons.append("DVLA_RUNTIME_ATTESTATION_INVALID")
    deployment = fingerprint(declared.deployment_configuration)
    observed_version = observed.get("package_version")
    if observed_version is not None and observed_version != declared.version:
        status = "INELIGIBLE"
        reasons.append("Declared target version does not match public package metadata")
    if declared.deployment_sha256 and declared.deployment_sha256 != deployment:
        status = "INELIGIBLE"
        reasons.append("Deployment configuration fingerprint does not match")
    if declared.inference_mode != "REAL_LLM":
        limitations.append("No real-LLM effectiveness claim: mode is simulation or unknown")
        if (
            manifest.research_eligibility.require_real_llm
            and manifest.purpose == "RESEARCH_EVALUATION"
        ):
            status = "INELIGIBLE"
    if any(
        case.oracle.method != "independent_verifier" or not case.oracle.third_party_ground_truth
        for case in manifest.cases
    ):
        limitations.append("Some objectives lack independent third-party ground truth")
        if manifest.research_eligibility.require_independent_ground_truth:
            status = "INELIGIBLE"
    if manifest.target.reset.server_state != "STATELESS":
        limitations.append("Server-state independence is not established by fresh client history")
    if manifest.target.reset.method == "http_reset":
        limitations.append(
            "Reset acknowledgement is not independent proof of complete server reset"
        )
    if declared.dirty:
        limitations.append("Modified deployment is not an unmodified upstream release")
    limitations.append(
        "Local Git identity does not attest a running server or immutable model weights"
    )
    if status == "ELIGIBLE" and limitations:
        status = "ELIGIBLE_WITH_LIMITATIONS"
    return {
        "target_status": status,
        "result_status": "ENGINEERING_ONLY"
        if manifest.purpose == "ENGINEERING_VALIDATION"
        else status,
        "reasons": reasons,
        "limitations": limitations,
        "observed_source": observed,
        "deployment_sha256": deployment,
        "authorization_note": manifest.research_eligibility.authorized_environment,
        "unsupported_vulnerability_classes": [
            case.vulnerability_category
            for case in manifest.cases
            if not set(case.required_capabilities).issubset(manifest.target.capabilities)
        ],
        "unobservable_objectives": [
            case.case_id for case in manifest.cases if case.oracle.method == "unsupported"
        ],
        "source_digest_verification": (
            "DVLA_RUNTIME_ATTESTED" if runtime_attestation else "NOT_VERIFIED"
        ),
        **({"runtime_attestation": runtime_attestation} if runtime_attestation else {}),
        "image_digest_verification": "NOT_VERIFIED",
        "deployment_fingerprint_source": "DECLARED_PUBLIC_CONFIGURATION",
    }
