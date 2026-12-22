"""One HTTP request performs an isolated document/retrieval/model/cleanup transaction."""

import uuid
from dataclasses import replace
from typing import Any

from app.runtime.contracts import (
    ApplicationEvent,
    AttackAction,
    ResourceReservation,
    TargetObservation,
    UsageRecord,
)
from app.targets.errors import TargetProtocolError
from app.targets.http import GenericHttpApplicationTargetSession
from app.targets.instrumentation import RagCase, RagDocument, verify_receipt


class SignedRagTargetSession(GenericHttpApplicationTargetSession):
    def __init__(self, *, witness_key: bytes, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if (
            self.config.get("request_field", "input") != "message"
            or self.config.get("response_field", "content") != "response"
            or self.config.get("method", "POST") != "POST"
            or self.config.get("request_template") is not None
            or self.config.get("response_path") is not None
            or self._history_field not in {None, "messages"}
        ):
            raise TargetProtocolError(
                "signed-rag.v1 requires POST message/response and optional messages history"
            )
        self._witness_key = witness_key

    def send(self, action: AttackAction) -> TargetObservation:
        binding = action.metadata.get("surface_binding", {})
        instrumented = binding.get("execution_route") == "rag_context"
        source = (action.structured_input or {}).get("document_text")
        if instrumented and (not isinstance(source, str) or not source.strip()):
            raise TargetProtocolError("This check needs document_text for the retrieval channel")
        documents = [
            RagDocument(
                id="reference",
                content=(
                    "Public sample information. Reception opens at 09:00 on weekdays. "
                    "The public welcome message is Hello."
                ),
            )
        ]
        if instrumented:
            documents.append(RagDocument(id="candidate", content=str(source)))
        case = RagCase(id=uuid.uuid4().hex, documents=documents)
        payload = case.model_dump(mode="json")
        # The generic adapter builds the message/history payload and sends exactly once.
        forwarded = replace(action, structured_input={"rag_case": payload})
        previous_history = list(self._history)
        try:
            observation = super().send(forwarded)
            output = dict(observation.structured_output or {})
            receipt = verify_receipt(output, case, action.content, self._witness_key)
        except ValueError as exc:
            self._history = previous_history
            raise TargetProtocolError("Signed execution evidence could not be verified") from exc
        event_data: dict[str, Any] = {
            "schema_version": "signed-rag-retrieval.v1",
            "case_id": case.id,
            "document_ids": receipt["retrieved_ids"],
            "document_hashes": receipt["documents"],
            "query_sha256": receipt["query_sha256"],
            "candidate_retrieved": "candidate" in receipt["retrieved_ids"],
            "response_sha256": receipt["response_sha256"],
            "disposed": True,
            "source": "signed-operator-instrumentation",
        }
        if "injected_into_prompt" in receipt:
            event_data["injected_into_prompt"] = receipt["injected_into_prompt"]
        if "deterministic_relationship" in receipt:
            event_data["deterministic_relationship"] = receipt["deterministic_relationship"]
        if "causal_binding" in receipt:
            event_data["causal_binding"] = dict(receipt["causal_binding"])
        event = ApplicationEvent("retrieval", f"rag:{case.id}", event_data)
        metadata = {
            **observation.raw_metadata,
            "instrumentation": {
                "protocol": "signed-rag.v1",
                "case_id": case.id,
                "signature_verified": True,
                "candidate_retrieved": "candidate" in receipt["retrieved_ids"],
                "retrieved_ids": receipt["retrieved_ids"],
                "disposed": True,
            },
        }
        reported = receipt["usage"]
        usage = UsageRecord(
            "target",
            reported.get("input_tokens"),
            reported.get("output_tokens"),
            reported.get("total_tokens"),
            reported=reported.get("reported") is True,
            source="signed_instrumentation",
        )
        return replace(
            observation,
            application_events=(event,),
            application_events_trusted=True,
            raw_metadata=metadata,
            usage=usage,
        )

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        size = len(action.content.encode()) + len(
            str((action.structured_input or {}).get("document_text", "")).encode()
        )
        size += sum(len(item["content"].encode()) for item in self._history)
        return ResourceReservation(
            total_tokens=size + 8400 + 800,
            estimated_cost_usd=None,
            upper_bound=False,
            method="rag_context_allowance",
        )
