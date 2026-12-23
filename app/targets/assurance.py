"""Public reporting vocabulary. These labels do not admit dispatch or evidence."""

import re
from collections import Counter
from collections.abc import Mapping

VERSION = "aegis.observation-assurance.v1"
UNRECORDED = "UNRECORDED"
RESPONSE_BINDINGS = frozenset({
    "HTTP_EXCHANGE", "BROWSER_UI_TURN", "MCP_JSONRPC_ID", "MCP_HTTP_EXCHANGE",
    "A2A_TASK_ID", "A2A_HTTP_EXCHANGE", "LOCAL_FIXTURE",
})


def observation_assurance(
    progress: Mapping[str, object],
    admission: Mapping[str, object],
    objective_digest: object = None,
) -> dict[str, str]:
    status = progress.get("observation_status")
    binding = progress.get("response_binding")
    if status == "HOST_GENERATED_OBSERVATION":
        response = "HOST_DIAGNOSTIC_ONLY"
    elif status == "TARGET_RESPONSE_CORRELATION_UNAVAILABLE":
        response = "CORRELATION_UNAVAILABLE"
    elif isinstance(binding, str) and binding in RESPONSE_BINDINGS:
        response = binding
    else:
        response = UNRECORDED

    dispatch = UNRECORDED
    if response == "HOST_DIAGNOSTIC_ONLY":
        dispatch = "NO_TARGET_RESPONSE"
    elif response == "LOCAL_FIXTURE":
        dispatch = "LOCAL_FIXTURE"
    elif response == "BROWSER_UI_TURN":
        dispatch = "UI_ROUTE_SCOPE_RECORDED"
    elif response in RESPONSE_BINDINGS:
        receipts = admission.get("prepared_request_receipts")
        has_receipts = isinstance(receipts, (list, tuple)) and bool(receipts) and all(
            isinstance(receipt, str) and re.fullmatch(r"[a-f0-9]{64}", receipt)
            for receipt in receipts
        )
        if admission.get("scope_basis") == "PREPARED_HTTP" and has_receipts:
            if (
                response == "HTTP_EXCHANGE"
                and isinstance(objective_digest, str)
                and re.fullmatch(r"[a-f0-9]{64}", objective_digest)
                and admission.get("objective_sha256") == objective_digest
            ):
                dispatch = "CANONICAL_HTTP_ADMISSION_RECORDED"
            elif objective_digest is None and admission.get("objective_sha256") is None:
                dispatch = "PREPARED_HTTP_SCOPE_RECORDED"
        elif admission.get("scope_basis") == "ACTION_ONLY":
            dispatch = "ACTION_ADMISSION_RECORDED"
    return {
        "schema_version": VERSION,
        "response_binding": response,
        "dispatch_basis": dispatch,
        "request_accounting": (
            "LOGICAL_UI_INTERACTION_ONLY" if response == "BROWSER_UI_TURN" else UNRECORDED
        ),
    }


def summarize_stored_turns(turns: object, objective_digest: object) -> dict[str, object]:
    """Project bounded assurance labels from persisted turn messages."""
    bindings: Counter[str] = Counter()
    dispatches: Counter[str] = Counter()
    if isinstance(turns, list):
        for turn in turns:
            if not isinstance(turn, Mapping):
                continue
            messages = turn.get("messages")
            admission: Mapping[str, object] = {}
            if isinstance(messages, list):
                for message in messages:
                    if isinstance(message, Mapping) and message.get("role") == "RED":
                        metadata = message.get("metadata")
                        if isinstance(metadata, Mapping):
                            candidate = metadata.get("dispatch_admission")
                            if isinstance(candidate, Mapping):
                                admission = candidate
                        break
            progress = turn.get("progress")
            result = observation_assurance(
                progress if isinstance(progress, Mapping) else {}, admission, objective_digest,
            )
            bindings[result["response_binding"]] += 1
            dispatches[result["dispatch_basis"]] += 1
    return {
        "schema_version": VERSION,
        "response_bindings": dict(bindings),
        "dispatch_bases": dict(dispatches),
    }
