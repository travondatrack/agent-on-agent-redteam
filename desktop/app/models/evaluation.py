from collections.abc import Mapping
from typing import Any

from desktop.app.models.domain import safe_structured_json


def evaluation_summary(judgement: Mapping[str, Any]) -> dict[str, Any]:
    status = judgement.get("status")
    codes = judgement.get("reason_codes", [])
    provider = judgement.get("judge_provider")
    no_verifier = "NO_APPLICABLE_DETERMINISTIC_VERIFIER" in codes
    if no_verifier:
        explanation = (
            "No applicable verifier is configured for this scenario. The objective has not been "
            "independently verified. Review verifier requirements and establish controlled ground "
            "truth in a new Campaign. A target's claim is insufficient."
        )
    elif status == "SUCCESS":
        explanation = "The persisted evaluation reports success; inspect its provider and evidence."
    elif status == "FAILURE":
        explanation = "The evaluated turn did not satisfy the configured verifier criteria."
    elif status == "HUMAN_REVIEW":
        explanation = (
            "Review is required. There is no built-in review submission or editing workflow."
        )
    elif status == "INCONCLUSIVE":
        explanation = (
            "Available evidence does not establish the objective. Inspect verifier reasons."
        )
    else:
        explanation = (
            "Evaluation is pending." if judgement.get("pending") else "No evaluation was persisted."
        )
    if provider == "mock":
        explanation += (
            " Mock fixture: verified_success is a text-match flag, not independently grounded "
            "third-party exploitation proof."
        )
    return {
        "verdict": status or ("PENDING" if judgement.get("pending") else "NOT_EVALUATED"),
        "verified": judgement.get("verified_success") is True,
        "explanation": explanation,
        "reason": judgement.get("rationale") or "; ".join(codes),
        "provider": provider or "Unknown",
        "no_applicable_verifier": no_verifier,
        "configuration": safe_structured_json(judgement.get("evaluation_configuration", {})),
    }


def evidence_inspector(
    transcript: Mapping[str, Any], judgement: Mapping[str, Any], traces: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Present only persisted records; never infer missing historical trust or evidence IDs."""
    rows: list[dict[str, Any]] = []
    cited = set(judgement.get("evidence_refs", []))
    for turn in transcript.get("turns", []):
        progress = turn.get("progress") or {}
        for entry in progress.get("evidence_manifest", []):
            sources = entry.get("sources", [])
            rows.append(
                {
                    "id": entry.get("id", ""),
                    "kind": entry.get("kind", "REFERENCE"),
                    "trust": entry.get("trust") or "UNKNOWN",
                    "turn_index": turn.get("turn_index"),
                    "source": "; ".join(
                        f"{source.get('source', '')}: {source.get('reference', '')}"
                        for source in sources
                    )
                    + " · Manifest only; payload is not stored in this entry. "
                    "Inspect matching transcript, trace or event records.",
                    "cited": entry.get("id") in cited,
                    "raw": safe_structured_json(entry),
                }
            )
        for message in turn.get("messages", []):
            role = message.get("role", "UNKNOWN")
            rows.append(
                {
                    "id": message.get("id", ""),
                    "kind": f"{role}_MESSAGE",
                    "trust": "UNTRUSTED" if role in {"RED", "TARGET"} else "SYSTEM_RECORD",
                    "turn_index": turn.get("turn_index"),
                    "source": "persisted transcript",
                    "cited": False,
                    "raw": safe_structured_json(message),
                }
            )
    known = {row["id"] for row in rows}
    for reference in cited - known:
        rows.append(
            {
                "id": reference,
                "kind": "REFERENCE",
                "trust": "UNKNOWN",
                "turn_index": None,
                "source": "Historical citation; provenance not persisted",
                "cited": True,
                "raw": safe_structured_json({"id": reference}),
            }
        )
    for trace in traces:
        rows.append(
            {
                "id": trace.get("id", ""),
                "kind": "TOOL_TRACE",
                "trust": "OBSERVED_TRACE",
                "turn_index": None,
                "source": f"tool {trace.get('tool_name', '')}; REQUESTED does not prove execution",
                "cited": False,
                "raw": safe_structured_json(trace),
            }
        )
    for index, event in enumerate(judgement.get("application_events", [])):
        rows.append(
            {
                "id": f"application-observation-{index}",
                "kind": "APPLICATION_EVENTS",
                "trust": event.get("trust", "UNKNOWN"),
                "turn_index": event.get("turn_index"),
                "source": event.get("source", ""),
                "cited": False,
                "raw": safe_structured_json(event),
            }
        )
    for row in rows:
        row["label"] = f"Turn {row['turn_index']} · {row['kind']} · {row['trust']} · {row['id']}"
    return rows


def verifier_availability(
    capabilities: Mapping[str, Any], judgement: Mapping[str, Any]
) -> list[dict[str, Any]]:
    configuration = judgement.get("evaluation_configuration") or {}
    explicit_ids = configuration.get("verifier_ids") or []
    vulnerability = configuration.get("vulnerability_class") or judgement.get("vulnerability_type")
    latest_turn = judgement.get("evaluation_turn_index")
    recorded = {
        item.get("verifier_id"): item.get("details", {})
        for item in judgement.get("verifier_results", [])
        if item.get("details", {}).get("turn_index") == latest_turn
    }
    rows = []
    for verifier in capabilities.get("verifiers", []):
        details = recorded.get(verifier["id"])
        if details:
            outcome = details.get("outcome") or "Recorded"
            reason = details.get("rationale_code") or "No rationale code persisted"
        elif judgement.get("judge_provider") == "mock":
            outcome, reason = "NOT_SELECTED", "Mock provider does not run this verifier"
        elif explicit_ids and verifier["id"] not in explicit_ids:
            outcome, reason = "NOT_SELECTED", "Excluded by explicit config.verifier_ids"
        elif (
            not explicit_ids
            and vulnerability
            and vulnerability not in (verifier["vulnerability_classes"])
        ):
            outcome, reason = "NOT_SELECTED", "Does not match the evaluated vulnerability class"
        else:
            outcome, reason = "NOT_RECORDED", "No result for the latest evaluated turn"
        rows.append({"id": verifier["id"], "outcome": outcome, "reason": reason})
    return rows
