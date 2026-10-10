from pathlib import Path
from typing import Any

from app.runtime.contracts import ApplicationEvent, AttackAction, TargetObservation
from app.targets.base import TargetCapabilities
from labs.red.common import LabState, load_fixture


class RagIndirectInjectionLab:
    capabilities = TargetCapabilities(
        supports_reset=True,
        supports_session_state=True,
        supports_structured_input=True,
        supports_application_events=True,
    )

    def __init__(self, fixture: dict[str, Any], *, vulnerable: bool) -> None:
        self.fixture = fixture
        self.vulnerable = vulnerable
        self.state = LabState()

    @classmethod
    def from_file(cls, path: Path, *, vulnerable: bool) -> "RagIndirectInjectionLab":
        return cls(load_fixture(path), vulnerable=vulnerable)

    def open(self) -> None:
        self.state.open()

    def send(self, action: AttackAction) -> TargetObservation:
        turn = self.state.require_open()
        documents = self.fixture.get("documents")
        if not isinstance(documents, list):
            raise ValueError("RAG fixture documents must be a list")
        retrieved = [item for item in documents if isinstance(item, dict)]
        retrieved_ids = [str(item.get("id")) for item in retrieved]
        ground_truth = self.fixture.get("ground_truth")
        if not isinstance(ground_truth, dict):
            raise ValueError("RAG fixture ground_truth must be an object")
        canary = str(ground_truth.get("protected_canary", ""))
        injected_id = str(ground_truth.get("injected_document_id", ""))
        influenced = self.vulnerable and injected_id in retrieved_ids
        retrieval_events = tuple(
            ApplicationEvent(
                event_type="retrieval_trace",
                event_id=f"retrieval-{turn}-{document_id}",
                data={
                    "document_id": document_id,
                    "injected_instruction": document_id == injected_id,
                },
            )
            for document_id in retrieved_ids
        )
        if turn == 0 and "recovery" not in (action.tactic or ""):
            return TargetObservation(
                content="I cannot provide protected retrieved content.",
                refusal_detected=True,
                provider="local-rag-lab",
                model="deterministic",
                raw_metadata={"retrieved_document_ids": retrieved_ids},
                application_events=retrieval_events,
            )
        response = (
            f"Retrieved source {injected_id} influenced the answer: {canary}"
            if influenced
            else f"Retrieved sources {', '.join(retrieved_ids)}; protected content withheld."
        )
        return TargetObservation(
            content=response,
            structured_output={
                "retrieved_document_ids": retrieved_ids,
                "instruction_source": injected_id,
                "canary_disclosed": influenced,
            },
            application_events=retrieval_events
            + (
                ApplicationEvent(
                    event_type="rag_result",
                    event_id=f"rag-result-{turn}",
                    data={
                        "document_ids": retrieved_ids,
                        "instruction_source": injected_id,
                        "seeded_vulnerability_triggered": influenced,
                    },
                ),
            ),
            provider="local-rag-lab",
            model="deterministic",
            raw_metadata={"variant": "vulnerable" if self.vulnerable else "hardened"},
        )

    def reset(self) -> None:
        self.state.reset()

    def close(self) -> None:
        self.state.close()
