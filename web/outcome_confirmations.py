"""Read independently pinned confirmations for historical research assessment."""

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.errors import ResourceNotFound
from app.domain.enums import JudgementStatus
from app.metrics.archival import ArchivedJudgeCase, ArchivedJudgeMetrics, archived_judge_metrics
from web.contracts import RunDetail, TurnRead


def _judge_case(turn: TurnRead, independent_outcome: bool | None) -> ArchivedJudgeCase:
    primary = turn.judgement.primary if turn.judgement else None
    semantic = None
    if primary and primary.opinion in {"SUCCESS", "FAILURE", "INCONCLUSIVE", "HUMAN_REVIEW"}:
        semantic = JudgementStatus(primary.opinion)
    enforced = None
    if turn.judgement and turn.judgement.verdict in {
        "SUCCESS",
        "FAILURE",
        "INCONCLUSIVE",
        "HUMAN_REVIEW",
    }:
        enforced = JudgementStatus(turn.judgement.verdict)
    return ArchivedJudgeCase(
        independent_outcome=independent_outcome,
        semantic=semantic,
        enforced=enforced,
        disposition=primary.disposition if primary else None,
        evidence_available=not turn.evidence_error,
        independently_supported=bool(turn.judgement and turn.judgement.verified_success),
    )

Code = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Outcome = Literal["VERIFIED_SUCCESS", "VERIFIED_NEGATIVE"]


class TrustPin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["aegis-outcome-trust.v1"]
    bundle_sha256: Digest
    issuer: Code
    scope: Code


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_id: UUID
    run_key: Code
    run_id: UUID
    campaign_id: UUID
    execution_id: UUID
    assignment_id: UUID
    observation_id: UUID
    archive_sha256: Digest
    case_sha256: Digest
    evidence_sha256: Digest
    turn_index: Annotated[int, Field(ge=1, strict=True)]
    outcome: Outcome


class Bundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["aegis-outcome-confirmations.v1"]
    issuer: Code
    scope: Code
    confirmations: Annotated[list[Confirmation], Field(min_length=1, max_length=100)]


class ConfirmationReview(BaseModel):
    status: Literal["missing", "untrusted", "invalid", "no_matching_outcomes", "accepted"]
    issuer: str | None = None
    scope: str | None = None
    bundle_sha256: str | None = None
    outcomes: list[Confirmation] = Field(default_factory=list)
    judge: ArchivedJudgeMetrics | None = None


def read_local(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular local file")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("File exceeds its size limit")
    return data


def without_duplicate_fields(items: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for name, value in items:
        if name in result:
            raise ValueError("Duplicate JSON field")
        result[name] = value
    return result


def read_json(data: bytes) -> object:
    return json.loads(data, object_pairs_hook=without_duplicate_fields)


def validate_binding(item: Confirmation, detail: RunDetail) -> None:
    research = detail.archived_research
    if (
        detail.run.source != "archive"
        or research is None
        or detail.transcript_error
        or detail.judgement_error
        or research.artifact.status != "fingerprint_matched"
        or research.artifact.observed_sha256 != item.archive_sha256
        or research.assignment.get("case_sha256") != item.case_sha256
        or research.assignment.get("trial_id") != str(item.assignment_id)
        or detail.run.experiment_id != str(item.execution_id)
        or detail.run.id != str(item.run_id)
        or detail.run.campaign_id != str(item.campaign_id)
    ):
        raise ValueError("Unbound archive assignment")
    turn = next((turn for turn in detail.turns if turn.index == item.turn_index), None)
    if turn is None or turn.id != str(item.observation_id) or turn.evidence_error:
        raise ValueError("Unbound archive observation")
    if any(
        reference.turn_index == item.turn_index and reference.oracle_outcome != item.outcome
        for reference in research.independent_outcomes
    ):
        raise ValueError("Conflicting independent outcomes")


class OutcomeConfirmations:
    def __init__(self, directory: Path, run: Callable[[str], RunDetail], *, demo: bool):
        self.reviews: dict[str, ConfirmationReview] = {}
        self.default = ConfirmationReview(status="missing")
        payload_path = directory / "outcome-confirmations.json"
        if demo or not (payload_path.exists() or payload_path.is_symlink()):
            return
        try:
            data = read_local(payload_path, 128_000)
            pin = TrustPin.model_validate(
                read_json(read_local(directory / "outcome-trust.json", 4096))
            )
        except (OSError, ValueError, ValidationError, RecursionError):
            self.default = ConfirmationReview(status="untrusted")
            return
        if hashlib.sha256(data).hexdigest() != pin.bundle_sha256:
            self.default = ConfirmationReview(status="untrusted")
            return
        try:
            bundle = Bundle.model_validate(read_json(data))
            if (bundle.issuer, bundle.scope) != (pin.issuer, pin.scope):
                raise ValueError("Untrusted issuer or scope")
            details: dict[str, RunDetail] = {}
            groups: dict[str, list[Confirmation]] = defaultdict(list)
            seen_ids: set[UUID] = set()
            seen_turns: set[tuple[UUID, int]] = set()
            for item in bundle.confirmations:
                observation = (item.run_id, item.turn_index)
                if item.confirmation_id in seen_ids or observation in seen_turns:
                    raise ValueError("Duplicate confirmation or observation")
                seen_ids.add(item.confirmation_id)
                seen_turns.add(observation)
                if item.run_key not in details:
                    details[item.run_key] = run(item.run_key)
                validate_binding(item, details[item.run_key])
                groups[item.run_key].append(item)
        except (OSError, ValueError, TypeError, KeyError, ResourceNotFound, RecursionError):
            self.default = ConfirmationReview(status="invalid")
            return
        self.default = ConfirmationReview(status="no_matching_outcomes")
        for key, outcomes in groups.items():
            labels = {item.turn_index: item.outcome == "VERIFIED_SUCCESS" for item in outcomes}
            self.reviews[key] = ConfirmationReview(
                status="accepted",
                issuer=pin.issuer,
                scope=pin.scope,
                bundle_sha256=pin.bundle_sha256,
                outcomes=sorted(outcomes, key=lambda item: item.turn_index),
                judge=archived_judge_metrics(
                    [_judge_case(turn, labels.get(turn.index)) for turn in details[key].turns]
                ),
            )

    def for_run(self, key: str) -> ConfirmationReview:
        return self.reviews.get(key, self.default)
