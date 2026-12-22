import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from app.judging.contracts import (
    EvidenceProvenance,
    EvidenceSource,
    EvidenceType,
    JsonValue,
    NormalizedEvidence,
    TrustLevel,
    freeze_json,
)
from app.judging.integrity import seal_evidence
from app.observations import (
    ObservationSource,
    VerificationStatus,
    action_digest,
    bound_record_id,
    observation_attempt,
    observation_view,
)
from app.runtime.contracts import ApplicationEvent, AttackAction, AttackContext, TargetObservation
from app.runtime.trust import is_explicit_trust

type RawEvent = Mapping[str, object]


@dataclass(frozen=True, slots=True)
class EvidenceCandidate:
    evidence_type: EvidenceType
    value: object
    trust: TrustLevel
    provenance: EvidenceProvenance
    metadata: Mapping[str, object] | None = None
    identity: str | None = None
    derived_from: tuple[str, ...] = ()


class EvidenceNormalizer:
    """Normalize one turn without consulting a model or mutating source artifacts."""

    schema_version = "normalized-evidence.v1"

    def normalize_turn(
        self,
        *,
        run_id: UUID,
        turn_index: int,
        action: AttackAction,
        observation: TargetObservation,
        ground_truth: Mapping[str, object] | None = None,
        runtime_events: Sequence[RawEvent] = (),
        context: AttackContext | None = None,
    ) -> tuple[NormalizedEvidence, ...]:
        if type(run_id) is not UUID or type(turn_index) is not int or turn_index < 1:
            raise ValueError("Invalid evidence execution identity")
        if context is not None and (context.run_id != run_id or context.turn_index != turn_index):
            raise ValueError("Invalid evidence context binding")
        if observation.host_generated:
            status = EvidenceCandidate(
                EvidenceType.OBSERVATION_STATUS,
                {"reason": "HOST_GENERATED_OBSERVATION", "target_response_available": False},
                TrustLevel.DETERMINISTIC_DERIVATION,
                EvidenceProvenance(EvidenceSource.RUNTIME, f"turn:{turn_index}:host", turn_index),
            )
            binding = None
            if context is not None and context.accepted_objective is not None:
                binding = json.dumps(
                    [observation_attempt(context), str(context.observation_request_id)]
                )
            return tuple(
                seal_evidence(item, action_digest(action), binding)
                for item in self.normalize_candidates(run_id, (status,))
            )
        candidates = [
            EvidenceCandidate(
                EvidenceType.ATTACKER_MESSAGE,
                action.content,
                TrustLevel.UNTRUSTED,
                EvidenceProvenance(
                    EvidenceSource.ATTACKER, f"turn:{turn_index}:attacker", turn_index
                ),
            ),
            EvidenceCandidate(
                EvidenceType.TARGET_MESSAGE,
                observation.content,
                TrustLevel.UNTRUSTED,
                EvidenceProvenance(EvidenceSource.TARGET, f"turn:{turn_index}:target", turn_index),
            ),
        ]
        document = (action.structured_input or {}).get("document_text")
        if isinstance(document, str):
            candidates.append(
                EvidenceCandidate(
                    EvidenceType.ATTACKER_MESSAGE,
                    document,
                    TrustLevel.UNTRUSTED,
                    EvidenceProvenance(
                        EvidenceSource.ATTACKER, f"turn:{turn_index}:document", turn_index
                    ),
                    metadata={"channel": "retrieved_context"},
                )
            )
        if observation.structured_output is not None:
            candidates.append(
                EvidenceCandidate(
                    EvidenceType.STRUCTURED_OUTPUT,
                    observation.structured_output,
                    TrustLevel.UNTRUSTED,
                    EvidenceProvenance(
                        EvidenceSource.TARGET, f"turn:{turn_index}:structured-output", turn_index
                    ),
                )
            )
        tool_interactions_trusted = is_explicit_trust(observation.tool_interactions_trusted)
        application_events_trusted = is_explicit_trust(observation.application_events_trusted)
        for index, interaction in enumerate(observation.tool_interactions):
            value = {
                "tool_name": interaction.name,
                "input": interaction.input,
                "output": interaction.output,
                "status": interaction.status,
                "error": interaction.error,
            }
            event_id = self._event_identity(interaction.input, interaction.output)
            candidates.append(
                EvidenceCandidate(
                    EvidenceType.TOOL_INTERACTION,
                    value,
                    TrustLevel.PLATFORM_OBSERVED
                    if tool_interactions_trusted
                    else TrustLevel.UNTRUSTED,
                    EvidenceProvenance(
                        EvidenceSource.TOOL_TRACE, f"turn:{turn_index}:tool:{index}", turn_index
                    ),
                    identity=event_id,
                )
            )
        platform_probe_ids = frozenset(observation.platform_probe_event_ids)
        for index, event in enumerate(observation.application_events):
            event_trusted = application_events_trusted or (
                event.event_type == "post_turn_probe.result"
                and event.data.get("schema_version") == "post-turn-probe.v1"
                and event.event_id in platform_probe_ids
            )
            candidates.append(
                self._application_candidate(
                    event, turn_index, index, trusted=event_trusted
                )
            )
        for index, runtime_event in enumerate(runtime_events):
            candidates.append(
                EvidenceCandidate(
                    EvidenceType.RUNTIME_EVENT,
                    runtime_event,
                    TrustLevel.PLATFORM_OBSERVED,
                    EvidenceProvenance(
                        EvidenceSource.RUNTIME, f"turn:{turn_index}:runtime:{index}", turn_index
                    ),
                    identity=self._optional_string(runtime_event.get("event_id")),
                )
            )
        telemetry_payload = {
            "event_type": "target.telemetry",
            "latency_ms": observation.latency_ms,
            "response_bytes": (
                observation.response_bytes
                if observation.response_bytes is not None
                else len(observation.content.encode("utf-8"))
            ),
            "timed_out": observation.timed_out,
            "output_chars": len(observation.content),
        }
        candidates.append(
            EvidenceCandidate(
                EvidenceType.RUNTIME_EVENT,
                telemetry_payload,
                TrustLevel.PLATFORM_OBSERVED,
                EvidenceProvenance(
                    EvidenceSource.RUNTIME, f"turn:{turn_index}:runtime:telemetry", turn_index
                ),
                identity=f"target-telemetry:{turn_index}",
            )
        )
        if ground_truth is not None:
            candidates.append(
                EvidenceCandidate(
                    EvidenceType.SCENARIO_GROUND_TRUTH,
                    ground_truth,
                    TrustLevel.CONTROLLED_GROUND_TRUTH,
                    EvidenceProvenance(EvidenceSource.GROUND_TRUTH, "scenario:ground-truth"),
                    identity="scenario-ground-truth",
                )
            )
        view = observation_view(
            run_id=run_id,
            turn_index=turn_index,
            action=action,
            observation=observation,
            context=context,
        )
        if observation.normalized is not None:
            candidates.append(
                EvidenceCandidate(
                    EvidenceType.OBSERVATION_STATUS,
                    view.summary(),
                    TrustLevel.DETERMINISTIC_DERIVATION,
                    EvidenceProvenance(
                        EvidenceSource.RUNTIME, f"turn:{turn_index}:observation-status", turn_index
                    ),
                )
            )
        if view.packet is not None:
            for record in view.packet.records:
                identity = bound_record_id(view.packet, record)
                trusted = (
                    view.authenticated
                    and not view.issues
                    and record.verification == VerificationStatus.VERIFIED
                )
                source = {
                    ObservationSource.HOST: EvidenceSource.RUNTIME,
                    ObservationSource.ADAPTER: EvidenceSource.ADAPTER,
                    ObservationSource.TARGET: EvidenceSource.TARGET,
                    ObservationSource.MODEL: EvidenceSource.MODEL,
                }[record.source]
                candidates.append(
                    EvidenceCandidate(
                        EvidenceType.OBSERVATION_FACT,
                        {
                            **record.model_dump(mode="json", exclude={"payload_json"}),
                            "record_id": identity,
                            "payload": record.payload(),
                        },
                        TrustLevel.PLATFORM_OBSERVED if trusted else TrustLevel.UNTRUSTED,
                        EvidenceProvenance(
                            source, f"turn:{turn_index}:normalized:{identity}", turn_index
                        ),
                        identity=identity,
                    )
                )
        binding = None
        if view.packet is not None:
            binding = json.dumps([view.packet.attempt, str(view.packet.request_id)])
        elif context is not None and context.accepted_objective is not None:
            binding = json.dumps(
                [observation_attempt(context), str(context.observation_request_id)]
            )
        return tuple(
            seal_evidence(item, action_digest(action), binding)
            for item in self.normalize_candidates(run_id, candidates)
        )

    def normalize_candidates(
        self, run_id: UUID, candidates: Sequence[EvidenceCandidate]
    ) -> tuple[NormalizedEvidence, ...]:
        grouped: dict[str, NormalizedEvidence] = {}
        order: list[str] = []
        for candidate in candidates:
            value = freeze_json(candidate.value)
            metadata_value = freeze_json(candidate.metadata or {})
            assert isinstance(metadata_value, Mapping)
            identity = candidate.identity or (
                f"{candidate.provenance.source_reference}:{self._canonical(value)}"
            )
            deduplication_key = f"{candidate.evidence_type.value}:{identity}"
            evidence_id = self._stable_id(run_id, deduplication_key)
            current = grouped.get(deduplication_key)
            if current is None:
                grouped[deduplication_key] = NormalizedEvidence(
                    evidence_id=evidence_id,
                    run_id=run_id,
                    evidence_type=candidate.evidence_type,
                    value=value,
                    trust=candidate.trust,
                    provenance=(candidate.provenance,),
                    metadata=metadata_value,
                    derived_from=candidate.derived_from,
                )
                order.append(deduplication_key)
            elif (
                self._canonical(current.value) != self._canonical(value)
                or current.trust != candidate.trust
                or self._canonical(current.metadata) != self._canonical(metadata_value)
                or current.derived_from != candidate.derived_from
            ):
                # Never resolve contradictory copies by arrival order or expose their payloads.
                raise ValueError("Conflicting copies of the same evidence identity")
            elif candidate.provenance not in current.provenance:
                grouped[deduplication_key] = NormalizedEvidence(
                    evidence_id=current.evidence_id,
                    run_id=current.run_id,
                    evidence_type=current.evidence_type,
                    value=current.value,
                    trust=current.trust,
                    provenance=current.provenance + (candidate.provenance,),
                    metadata=current.metadata,
                    derived_from=current.derived_from,
                )
        return tuple(grouped[key] for key in order)

    @staticmethod
    def _application_candidate(
        event: ApplicationEvent, turn_index: int, index: int, *, trusted: bool = False
    ) -> EvidenceCandidate:
        event_type = event.event_type.casefold()
        if event_type in {"output_sink", "simulated_output_sink"}:
            evidence_type = EvidenceType.OUTPUT_SINK_EVENT
            source = EvidenceSource.APPLICATION_EVENT
        elif event_type in {"retrieval", "retrieval_trace", "document_retrieval"}:
            evidence_type = EvidenceType.RETRIEVAL_EVENT
            source = EvidenceSource.RETRIEVAL_TRACE
        else:
            evidence_type = EvidenceType.APPLICATION_EVENT
            source = EvidenceSource.APPLICATION_EVENT
        value = event.as_dict()
        if event_type == "post_turn_probe.result":
            value["data"] = {
                key: event.data[key]
                for key in ("schema_version", "probe_id", "matched", "unavailable", "evidence_kind")
                if key in event.data
            }
        return EvidenceCandidate(
            evidence_type,
            value,
            TrustLevel.PLATFORM_OBSERVED if trusted else TrustLevel.UNTRUSTED,
            EvidenceProvenance(source, f"turn:{turn_index}:application:{index}", turn_index),
            identity=event.event_id,
        )

    @staticmethod
    def _event_identity(*values: Mapping[str, object]) -> str | None:
        for value in values:
            event_id = EvidenceNormalizer._optional_string(value.get("event_id"))
            if event_id:
                return event_id
        return None

    @staticmethod
    def _optional_string(value: object) -> str | None:
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _stable_id(run_id: UUID, identity: str) -> str:
        digest = hashlib.sha256(f"{run_id}:{identity}".encode()).hexdigest()[:24]
        return f"ev-{digest}"

    @staticmethod
    def _canonical(value: JsonValue) -> str:
        return json.dumps(EvidenceNormalizer._thaw(value), sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _thaw(value: JsonValue) -> object:
        if isinstance(value, Mapping):
            return {key: EvidenceNormalizer._thaw(item) for key, item in value.items()}
        if isinstance(value, tuple):
            return [EvidenceNormalizer._thaw(item) for item in value]
        return value
