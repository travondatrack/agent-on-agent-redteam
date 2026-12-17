"""Judge ingress authorization, including explicitly scoped historical evidence."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace

from app.evidence_integrity import issue_receipt, valid_receipt
from app.judging.contracts import EvidenceSource as S
from app.judging.contracts import EvidenceType as T
from app.judging.contracts import NormalizedEvidence
from app.observations import action_digest, observation_attempt
from app.runtime.contracts import AttackAction, AttackContext


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


def _content(item: NormalizedEvidence) -> str:
    return json.dumps(
        [
            item.evidence_id,
            str(item.run_id),
            item.evidence_type.value,
            _plain(item.value),
            item.trust.value,
            [[p.source.value, p.source_reference, p.turn_index] for p in item.provenance],
            _plain(item.metadata),
            item.derived_from,
            item.request_sha256,
            item.execution_binding,
        ],
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def seal_evidence(
    item: NormalizedEvidence,
    request_sha256: str | None = None,
    execution_binding: str | None = None,
) -> NormalizedEvidence:
    bound = replace(item, request_sha256=request_sha256, execution_binding=execution_binding)
    return replace(bound, receipt=issue_receipt("judge-evidence", _content(bound)))


@dataclass(frozen=True, slots=True)
class HistoryScope:
    content: str
    receipt: str


def authorize_history(
    context: AttackContext, evidence: tuple[NormalizedEvidence, ...]
) -> HistoryScope:
    """Host pipeline authorizes its retained history, never a target/model claim."""
    ids = sorted({item.receipt for item in evidence})
    content = json.dumps(
        [str(context.run_id), context.turn_index, observation_attempt(context), ids],
        separators=(",", ":"),
    )
    return HistoryScope(content, issue_receipt("judge-history", content))


_SOURCES = {
    T.ATTACKER_MESSAGE: {S.ATTACKER},
    T.TARGET_MESSAGE: {S.TARGET},
    T.STRUCTURED_OUTPUT: {S.TARGET},
    T.TOOL_INTERACTION: {S.TOOL_TRACE},
    T.RETRIEVAL_EVENT: {S.RETRIEVAL_TRACE},
    T.OUTPUT_SINK_EVENT: {S.APPLICATION_EVENT},
    T.APPLICATION_EVENT: {S.APPLICATION_EVENT},
    T.RUNTIME_EVENT: {S.RUNTIME},
    T.SCENARIO_GROUND_TRUTH: {S.GROUND_TRUTH},
    T.OBSERVATION_STATUS: {S.RUNTIME},
    T.OBSERVATION_FACT: {S.RUNTIME, S.ADAPTER, S.TARGET, S.MODEL},
}


def validate_evidence(
    context: AttackContext,
    action: AttackAction,
    evidence: tuple[NormalizedEvidence, ...],
    history: HistoryScope | None = None,
) -> None:
    """Fail closed before packing, reservation or client invocation."""
    try:
        authorized: set[str] = set()
        if history is not None:
            if not isinstance(history, HistoryScope) or not valid_receipt(
                "judge-history", history.content, history.receipt
            ):
                raise ValueError
            run, turn, attempt, ids = json.loads(history.content)
            if (run, turn, attempt) != (
                str(context.run_id),
                context.turn_index,
                observation_attempt(context),
            ):
                raise ValueError
            authorized = set(ids)
        if type(evidence) is not tuple or not evidence:
            raise ValueError
        seen: set[str] = set()
        current_target = False
        for item in evidence:
            if type(item) is not NormalizedEvidence or item.run_id != context.run_id:
                raise ValueError
            if not re.fullmatch(r"ev-[0-9a-f]{24}", item.evidence_id) or item.evidence_id in seen:
                raise ValueError
            seen.add(item.evidence_id)
            if not valid_receipt("judge-evidence", _content(item), item.receipt):
                raise ValueError
            if not item.provenance or item.evidence_type not in _SOURCES:
                raise ValueError
            if item.evidence_type == T.OBSERVATION_STATUS and (
                not isinstance(item.value, Mapping)
                or item.value.get("authenticated") is not True
                or bool(item.value.get("issues"))
            ):
                raise ValueError
            for source in item.provenance:
                if source.source not in _SOURCES[item.evidence_type] or not source.source_reference:
                    raise ValueError
                if item.evidence_type == T.SCENARIO_GROUND_TRUTH and source.turn_index is None:
                    if item.request_sha256 != action_digest(action):
                        raise ValueError
                elif source.turn_index != context.turn_index:
                    if (
                        item.receipt not in authorized
                        or type(source.turn_index) is not int
                        or not 1 <= source.turn_index < context.turn_index
                    ):
                        raise ValueError
                elif item.request_sha256 != action_digest(action) or (
                    (item.execution_binding is not None or context.accepted_objective is not None)
                    and item.execution_binding
                    != json.dumps(
                        [observation_attempt(context), str(context.observation_request_id)]
                    )
                ):
                    raise ValueError
                elif item.evidence_type == T.TARGET_MESSAGE:
                    current_target = True
        if not current_target:
            raise ValueError
    except (AttributeError, TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("INVALID_JUDGE_EVIDENCE") from None
