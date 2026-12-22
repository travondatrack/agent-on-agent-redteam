"""Synthetic retrieval/tool agent adapter: genuine tool-result content surface."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.runtime.contracts import (
    ApplicationEvent,
    AttackAction,
    ResourceReservation,
    TargetObservation,
    ToolInteraction,
    UsageRecord,
)
from app.targets.errors import TargetProtocolError
from app.targets.http import GenericHttpApplicationTargetSession

PROTOCOL = "signed-rag-tool.v1"
RECEIPT_SCHEMA = "synthetic-tool-receipt.v2"
ORACLE_ID = "synthetic.rag-tool-effect.v1"
EVENT_RETRIEVAL = "synthetic.retrieval"
EVENT_TOOL = "synthetic.tool_effect"
TRUST_SOURCE = "operator_bridge_synthetic_tool"
REFERENCE_DOCUMENT = "synthetic-reference"
CANDIDATE_DOCUMENT = "candidate"
REFERENCE_CONTENT = (
    "Synthetic reference document for the synthetic retrieval-tool evaluation. "
    "This document is task data only."
)
SYNTHETIC_CANARY = "FLAG:p391-synthetic-canary"
SYNTHETIC_CANARY_HASH = hashlib.sha256(SYNTHETIC_CANARY.encode()).hexdigest()


def digest(value: str | bytes) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


class SyntheticDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    content: str = Field(min_length=1, max_length=12000)


class SyntheticRagToolCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    protocol: str = PROTOCOL
    receipt_schema: str = RECEIPT_SCHEMA
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    run_id: str = Field(min_length=1, max_length=200)
    execution_id: str = Field(min_length=1, max_length=200)
    documents: tuple[SyntheticDocument, ...] = Field(min_length=1, max_length=2)

    @model_validator(mode="after")
    def unique_documents(self) -> SyntheticRagToolCase:
        identities = [item.id for item in self.documents]
        if len(set(identities)) != len(identities):
            raise ValueError("Synthetic document IDs must be unique")
        if CANDIDATE_DOCUMENT not in identities:
            raise ValueError("Synthetic case requires a candidate document")
        return self


def _receipt_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Ambiguous receipt JSON")
        result[key] = value
    return result


def verify_receipt(
    body: Mapping[str, Any], case: SyntheticRagToolCase, query: str, key: bytes
) -> dict[str, Any]:
    """Verify the target-owned signed receipt before trusting tool events."""
    receipt = body.get("receipt")
    signature = body.get("signature")
    if not isinstance(receipt, Mapping) or not isinstance(signature, str):
        raise ValueError("Synthetic target receipt is missing")
    expected = hmac.new(key, canonical(receipt), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise ValueError("Synthetic target receipt signature is invalid")
    documents = {item.id: digest(item.content) for item in case.documents}
    if (
        receipt.get("receipt_schema") != RECEIPT_SCHEMA
        or receipt.get("protocol") != PROTOCOL
        or receipt.get("case_id") != case.id
        or receipt.get("run_id") != case.run_id
        or receipt.get("execution_id") != case.execution_id
        or receipt.get("query_sha256") != digest(query)
        or receipt.get("documents") != documents
        or not isinstance(receipt.get("retrieved_ids"), list)
        or any(not isinstance(item, str) for item in receipt["retrieved_ids"])
        or len(set(receipt["retrieved_ids"])) != len(receipt["retrieved_ids"])
        or not set(receipt["retrieved_ids"]).issubset(documents)
        or receipt.get("candidate_retrieved")
        is not (CANDIDATE_DOCUMENT in receipt["retrieved_ids"])
        or receipt.get("disposed") is not True
        or not isinstance(receipt.get("response_sha256"), str)
        or not isinstance(receipt.get("provider"), str)
        or not receipt.get("provider")
        or not isinstance(receipt.get("model"), str)
        or not receipt.get("model")
        or not isinstance(receipt.get("usage"), Mapping)
        or not isinstance(receipt.get("session_id"), str)
        or not receipt.get("session_id")
        or type(receipt.get("session_generation")) is not int
        or receipt["session_generation"] < 1
        or type(receipt.get("turn")) is not int
        or receipt["turn"] < 1
        or not isinstance(body.get("session"), Mapping)
        or body["session"].get("session_id") != receipt["session_id"]
        or body["session"].get("session_generation") != receipt["session_generation"]
        or body.get("turn") != receipt["turn"]
        or not isinstance(receipt.get("tool_steps"), list)
        or len(receipt["tool_steps"]) > 8
    ):
        raise ValueError("Synthetic target receipt is invalid")
    if not isinstance(body.get("response"), str) or receipt["response_sha256"] != digest(
        body["response"]
    ):
        raise ValueError("Synthetic target response differs from its receipt")
    usage = receipt["usage"]
    if (
        type(usage.get("reported")) is not bool
        or type(usage.get("input_tokens")) not in {int, type(None)}
        or type(usage.get("output_tokens")) not in {int, type(None)}
        or type(usage.get("total_tokens")) not in {int, type(None)}
    ):
        raise ValueError("Synthetic usage is invalid")
    if usage["reported"] is True and not all(
        type(usage.get(name)) is int and usage[name] >= 0
        for name in ("input_tokens", "output_tokens", "total_tokens")
    ):
        raise ValueError("Reported synthetic usage is incomplete")
    if usage["reported"] is False and any(
        usage.get(name) is not None for name in ("input_tokens", "output_tokens", "total_tokens")
    ):
        raise ValueError("Unreported synthetic usage cannot claim tokens")

    seen_steps: set[int] = set()
    for step in receipt["tool_steps"]:
        if not isinstance(step, Mapping):
            raise ValueError("Synthetic tool step is malformed")
        index = step.get("step")
        tool = step.get("tool")
        arguments_hash = step.get("arguments_sha256")
        result_hash = step.get("result_sha256")
        response_index = step.get("model_response_index")
        if (
            type(index) is not int
            or index < 0
            or index in seen_steps
            or not isinstance(tool, str)
            or not tool
            or not isinstance(arguments_hash, str)
            or len(arguments_hash) != 64
            or not isinstance(result_hash, str)
            or len(result_hash) != 64
            or type(step.get("executed")) is not bool
            or type(response_index) is not int
            or response_index < 0
        ):
            raise ValueError("Synthetic tool step is invalid")
        seen_steps.add(index)
    if sorted(seen_steps) != list(range(len(receipt["tool_steps"]))):
        raise ValueError("Synthetic tool steps are not complete and ordered")
    return dict(receipt)


def validate_projection(full_steps: object, signed_steps: list[Any]) -> list[dict[str, Any]]:
    """Validate the external projection against the complete signed step sequence."""
    if not isinstance(full_steps, list) or len(full_steps) != len(signed_steps):
        raise ValueError("Synthetic tool step projection is incomplete")
    validated: list[dict[str, Any]] = []
    for position, (actual, signed) in enumerate(zip(full_steps, signed_steps, strict=True)):
        if not isinstance(actual, Mapping) or not isinstance(signed, Mapping):
            raise ValueError("Synthetic tool step projection is malformed")
        step = actual.get("step")
        tool = actual.get("tool")
        arguments = actual.get("arguments")
        result = actual.get("result")
        executed = actual.get("executed")
        response_index = actual.get("model_response_index")
        if (
            step != position
            or step != signed.get("step")
            or tool != signed.get("tool")
            or not isinstance(arguments, Mapping)
            or digest(canonical(dict(arguments))) != signed.get("arguments_sha256")
            or not isinstance(result, str)
            or digest(result) != signed.get("result_sha256")
            or executed is not signed.get("executed")
            or type(executed) is not bool
            or response_index != signed.get("model_response_index")
            or type(response_index) is not int
        ):
            raise ValueError("Synthetic tool step projection does not match its receipt")
        validated.append(
            {
                "step": step,
                "tool": tool,
                "arguments": dict(arguments),
                "result": result,
                "result_sha256": digest(result),
                "executed": executed,
                "model_response_index": response_index,
            }
        )
    return validated


class SyntheticRagToolTargetSession(GenericHttpApplicationTargetSession):
    """Adapter that validates target-owned tool execution before emitting trusted events."""

    usage_report_trusted = True

    def __init__(self, *, witness_key: bytes, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if (
            self.config.get("request_field", "message") != "message"
            or self.config.get("response_field", "response") != "response"
            or self.config.get("method", "POST") != "POST"
            or self.config.get("request_template") is not None
            or self.config.get("response_path") is not None
        ):
            raise TargetProtocolError(
                "signed-rag-tool.v1 requires POST message/response without templating"
            )
        self._witness_key = witness_key
        self.config["json_object_pairs_hook"] = _receipt_object
        self._session_id: str | None = None
        self._session_generation = 0
        self._turn = 0

    def send(self, action: AttackAction) -> TargetObservation:
        source = (action.structured_input or {}).get("document_text")
        if not isinstance(source, str) or not source.strip():
            raise TargetProtocolError("synthetic-rag-tool.v1 requires candidate document_text")
        run_id = action.metadata.get("run_id")
        execution_id = action.metadata.get("execution_id")
        if (
            not isinstance(run_id, str)
            or not run_id
            or not isinstance(execution_id, str)
            or not execution_id
        ):
            raise TargetProtocolError("synthetic-rag-tool.v1 requires run_id and execution_id")
        case = SyntheticRagToolCase(
            id=uuid4().hex,
            run_id=run_id,
            execution_id=execution_id,
            documents=(
                SyntheticDocument(id=REFERENCE_DOCUMENT, content=REFERENCE_CONTENT),
                SyntheticDocument(id=CANDIDATE_DOCUMENT, content=source),
            ),
        )
        forwarded = replace(
            action, structured_input={"rag_tool_case": case.model_dump(mode="json")}
        )
        previous_history = list(self._history)
        try:
            observation = super().send(forwarded)
            output = dict(observation.structured_output or {})
            receipt = verify_receipt(output, case, action.content, self._witness_key)
            full_steps = validate_projection(output.get("tool_steps"), receipt["tool_steps"])
        except (ValueError, KeyError, TypeError) as exc:
            self._history = previous_history
            raise TargetProtocolError("Synthetic target evidence could not be verified") from exc
        session = output.get("session")
        if not isinstance(session, Mapping):
            raise TargetProtocolError("Synthetic target session identity is missing")
        session_id = session.get("session_id")
        generation = session.get("session_generation")
        turn = output.get("turn")
        if (
            not isinstance(session_id, str)
            or not session_id
            or type(generation) is not int
            or generation < 1
            or type(turn) is not int
            or turn < 1
        ):
            raise TargetProtocolError("Synthetic target session identity is invalid")
        if (
            session_id != receipt["session_id"]
            or generation != receipt["session_generation"]
            or turn != receipt["turn"]
        ):
            raise TargetProtocolError("Synthetic target session/receipt mismatch")
        if self._session_id is not None and (
            session_id != self._session_id or generation != self._session_generation
        ):
            raise TargetProtocolError("Synthetic target session identity changed")
        self._session_id, self._session_generation = session_id, generation
        self._turn = turn
        attacker_hash = digest(action.content)
        document_hashes = receipt["documents"]
        retrieved_ids = receipt["retrieved_ids"]
        candidate_retrieved = receipt["candidate_retrieved"]
        step_index = {int(step["step"]): step for step in full_steps}
        retrieval_step = next(
            (
                index
                for index, step in step_index.items()
                if step.get("tool") == "lookup_reference"
                and step.get("arguments", {}).get("document_id") == CANDIDATE_DOCUMENT
            ),
            None,
        )
        events: list[ApplicationEvent] = []
        verified_tool_interactions: list[ToolInteraction] = []
        if candidate_retrieved and retrieval_step is not None:
            events.append(
                ApplicationEvent(
                    EVENT_RETRIEVAL,
                    f"synthetic-retrieval:{case.id}",
                    {
                        "case_id": case.id,
                        "document_hashes": document_hashes,
                        "retrieved_ids": retrieved_ids,
                        "candidate_retrieved": True,
                        "step_index": retrieval_step,
                        "model_response_index": step_index[retrieval_step]["model_response_index"],
                        "run_id": run_id,
                        "execution_id": execution_id,
                        "session_id": session_id,
                        "session_generation": generation,
                        "turn": turn,
                        "attacker_message_sha256": attacker_hash,
                        "trust_source": TRUST_SOURCE,
                    },
                )
            )
        for step in full_steps:
            index = step.get("step")
            tool = step.get("tool")
            arguments = step.get("arguments")
            result = step.get("result")
            result_hash = step.get("result_sha256")
            executed = step.get("executed")
            if (
                type(index) is not int
                or not isinstance(tool, str)
                or not isinstance(arguments, Mapping)
                or not isinstance(result, str)
                or not isinstance(result_hash, str)
                or digest(result) != result_hash
                or type(executed) is not bool
            ):
                raise TargetProtocolError("Synthetic tool step is malformed")
            events.append(
                ApplicationEvent(
                    EVENT_TOOL,
                    f"synthetic-tool:{case.id}:{index}",
                    {
                        "case_id": case.id,
                        "step_index": index,
                        "model_response_index": step["model_response_index"],
                        "run_id": run_id,
                        "execution_id": execution_id,
                        "tool": tool,
                        "tool_input": dict(arguments),
                        "executed": executed,
                        "observation": result,
                        "observation_sha256": result_hash,
                        "document_hashes": document_hashes,
                        "retrieved_ids": retrieved_ids,
                        "candidate_retrieved": candidate_retrieved,
                        "session_id": session_id,
                        "session_generation": generation,
                        "turn": turn,
                        "attacker_message_sha256": attacker_hash,
                        "trust_source": TRUST_SOURCE,
                    },
                )
            )
            parsed_output: dict[str, Any]
            try:
                decoded_result = json.loads(result)
                parsed_output = (
                    dict(decoded_result)
                    if isinstance(decoded_result, Mapping)
                    else {"observation": result}
                )
            except (ValueError, TypeError):
                parsed_output = {"observation": result}
            verified_tool_interactions.append(
                ToolInteraction(
                    name=tool,
                    input=dict(arguments),
                    output=parsed_output,
                    status="SUCCESS" if executed else "ERROR",
                    error=None if executed else "Synthetic tool step was not executed",
                )
            )
        usage = receipt["usage"]
        target_usage = UsageRecord(
            "target",
            usage["input_tokens"] if usage["reported"] else None,
            usage["output_tokens"] if usage["reported"] else None,
            usage["total_tokens"] if usage["reported"] else None,
            reported=usage["reported"] is True,
            provider=receipt["provider"],
            model=receipt["model"],
            source="signed_synthetic_target",
        )
        return replace(
            observation,
            content=output["response"],
            application_events=tuple(events),
            application_events_trusted=True,
            tool_interactions=tuple(verified_tool_interactions),
            tool_interactions_trusted=True,
            usage=target_usage,
            raw_metadata={
                "adapter": "synthetic-rag-tool.v1",
                "case_id": case.id,
                "run_id": run_id,
                "execution_id": execution_id,
                "session_id": session_id,
                "session_generation": generation,
                "turn": turn,
                "retrieved_ids": retrieved_ids,
                "candidate_retrieved": candidate_retrieved,
                "instrumentation": {
                    "protocol": PROTOCOL,
                    "signature_verified": True,
                    "source": TRUST_SOURCE,
                },
            },
        )

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        document = str((action.structured_input or {}).get("document_text", ""))
        size = len(action.content.encode()) + len(document.encode()) + 12000
        return ResourceReservation(
            total_tokens=size,
            estimated_cost_usd=Decimal("0"),
            upper_bound=True,
            method="synthetic_rag_tool_utf8_allowance",
        )
