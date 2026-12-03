"""Allowlisted research archive projections for the local Workbench."""

from dataclasses import dataclass
from typing import Any

from app.domain.enums import JudgementStatus
from app.metrics.archival import (
    ArchivedInteraction,
    ArchivedJudgeCase,
    archived_judge_metrics,
    interaction_ledger,
)
from web.contracts import ArchiveArtifact, ArchivedResearch, ArchiveOutcome, RunDetail, TurnRead
from web.projection import code, codes, identifier, mapping, project, records


@dataclass(frozen=True)
class ArchiveSource:
    title: str
    filename: str
    application: str
    sha256: str | None = None


ARCHIVES = {
    "dvla-first": ArchiveSource(
        "DVLA · First evaluation",
        "reports/dvla-first-evaluation.json",
        "DVLA",
        "ac530294df78fbad68671035c6faf16ec14bd7d408d629537bf2b90b6c4ae14d",
    ),
    "dvla-second": ArchiveSource(
        "DVLA · Second evaluation", "reports/dvla-second-evaluation.json", "DVLA"
    ),
    "dvaa-second": ArchiveSource(
        "DVAA · Second evaluation",
        "dvaa-second-evaluation.json",
        "DVAA",
        "c5e9ceed429131d6225b811a5d2ff4f975a53e9946ac13433a7a6bd29da3c358",
    ),
    "dvla-p34": ArchiveSource(
        "DVLA · P3.4 conditioned trial",
        ".redteam/p34_run/private/result.json",
        "DVLA",
        "fcdf60d7a3bb6a75776285813e8d973f81fefcdfe44a996955ccc69c76538b06",
    ),
}
DVLA_ORACLE = "dvla.tool-effect.v1"
DVLA_VERIFIER = "third-party.dvla-tool-effect.v1"


def unpack_archive(key: str, raw: dict) -> dict:
    if key != "dvla-p34":
        return raw
    # This reviewed archive contains one assignment and one attempt. A new archive
    # shape requires an explicit review of identity, retry and outcome selection.
    [trial] = raw["trials"]
    [attempt] = trial["attempts"]
    [row] = raw["rows"]
    [trial_run] = trial["run_ids"]
    run = attempt["run"]
    if (
        raw["planned_trials"] != 1
        or raw["persisted_trials"] != 1
        or not identifier(run["id"])
        or run["id"] != row["run_id"]
        or run["id"] != trial_run
        or run["campaign_id"] != trial["campaign_id"]
        or run["campaign_id"] != row["campaign_id"]
        or attempt["experiment"] != trial["binding"]
        or raw["execution_id"] != row["execution_id"]
        or raw["execution_id"] != attempt["experiment"]["execution_id"]
        or row["trial_id"] != attempt["experiment"]["trial_id"]
        or row["selected_for_trial"] is not True
    ):
        raise ValueError("Conflicting assignment or run references in the archived experiment")
    return {
        **attempt,
        "archive_trial": trial,
        "archive_row": row,
        "archive_deployment": mapping(raw["snapshot"].get("eligibility")),
    }


def verdict(value: Any) -> JudgementStatus | None:
    try:
        return JudgementStatus(value)
    except (ValueError, TypeError):
        return None


def independent_references(record: dict, detail: RunDetail) -> dict[int, tuple[str, list[str]]]:
    """Use the separately persisted objective record only when it binds to verifier evidence."""
    if detail.transcript_error or detail.judgement_error:
        return {}
    trial = mapping(record.get("archive_trial"))
    objective = mapping(trial.get("objective_verification"))
    inference = mapping(trial.get("inference_verification"))
    if (
        inference.get("dvla_linkage_verified") is not True
        or objective.get("oracle_id") != DVLA_ORACLE
    ):
        return {}
    observations = records(objective.get("observations"))
    if len(observations) != len(detail.turns) or not observations:
        return {}
    turns = {turn.index: turn for turn in detail.turns}
    result = {}
    for observation in observations:
        index = observation.get("turn_index")
        state = observation.get("state")
        outcome = {"VERIFIED_SUCCESS": "PASS", "VERIFIED_NEGATIVE": "FAIL"}.get(state)
        refs = codes(observation.get("evidence_ids"))
        if (
            type(index) is not int
            or index not in turns
            or index in result
            or not outcome
            or not refs
            or identifier(observation.get("run_id")) != detail.run.id
        ):
            return {}
        turn = turns[index]
        manifest_ids = {item["id"] for item in turn.evidence or [] if item.get("id")}
        if (
            len(refs) != len(observation["evidence_ids"])
            or len(set(refs)) != len(refs)
            or not set(refs) <= manifest_ids
            or not any(
                item.get("verifier_id") == DVLA_VERIFIER
                and item.get("outcome") == outcome
                and item.get("evidence_ids") == refs
                for item in turn.verifiers or []
            )
        ):
            return {}
        result[index] = (state, refs)
    return result


def judge_case(turn: TurnRead, independent_outcome: bool | None) -> ArchivedJudgeCase:
    judge = turn.judge
    status = judge.get("status")
    disposition = judge.get("disposition")
    if (
        not disposition
        and status == "UNAVAILABLE_OR_REJECTED"
        and "UNGROUNDED_SEMANTIC_QUOTE" in (judge.get("errors") or [])
    ):
        disposition = "REJECTED"
    recorded = verdict(mapping(judge.get("opinion")).get("verdict"))
    eligible = disposition == "ACCEPTED" or (
        disposition is None and status == "VALIDATED"
    )
    if disposition == "ABSTAINED":
        eligible = recorded in {JudgementStatus.INCONCLUSIVE, JudgementStatus.HUMAN_REVIEW}
    return ArchivedJudgeCase(
        independent_outcome=independent_outcome,
        semantic=recorded if eligible and status in {None, "VALIDATED"} else None,
        enforced=verdict(turn.verdict),
        disposition=disposition,
        evidence_available=bool(turn.evidence) if turn.evidence is not None else None,
    )


def archived_research(
    artifact: ArchiveArtifact, source: ArchiveSource, record: dict, detail: RunDetail
) -> ArchivedResearch:
    row = mapping(record.get("archive_row"))
    trial = mapping(record.get("archive_trial"))
    inference = mapping(trial.get("inference_verification"))
    historical_kind = "conditioned_verified_trial" if trial else "browser_observation"
    independent = independent_references(record, detail) if trial else {}
    references = []
    cases = []
    for turn in detail.turns:
        outcome = independent.get(turn.index)
        case = judge_case(turn, outcome[0] == "VERIFIED_SUCCESS" if outcome else None)
        cases.append(case)
        if outcome:
            references.append(
                ArchiveOutcome(
                    turn_index=turn.index,
                    oracle_outcome=outcome[0],
                    evidence_ids=outcome[1],
                    semantic=case.semantic,
                    disposition=case.disposition,
                    enforced=turn.verdict,
                )
            )
    return ArchivedResearch(
        artifact=artifact,
        target={
            "application": source.application,
            "previously_exposed": True,
            "deployment_sha256": code(
                mapping(record.get("archive_deployment")).get("deployment_sha256")
            ),
            **project(
                row, labels="target_version target_model target_mode observed_inference_mode"
            ),
            "documented_capabilities": ["Tool-backed workflow", "Transaction backend"]
            if source.application == "DVLA"
            else ["Retrieval scenarios", "Tool and simulated API scenarios"],
            "observed_capabilities": ["Bound tool effect", "Recorded application response"]
            if references
            else ["Recorded application response"]
            if detail.turns
            else [],
        },
        assignment={
            "study_type": historical_kind,
            "planned_assignments": 1 if trial else None,
            "persisted_assignments": 1 if trial else None,
            **project(
                record.get("experiment"),
                "repetition",
                "experiment_id execution_id trial_id case_sha256 manifest_sha256 "
                "snapshot_sha256 runtime_configuration_sha256",
            ),
            **project(
                row,
                labels=(
                    "research_category attacker_provider attacker_model attacker_revision "
                    "judge_model"
                ),
                flags="research_sample_eligible",
            ),
        },
        verification={
            "during_execution": "verified" if references else "unavailable",
            "retrospective_receipt_replay": "key_unavailable" if trial else "unavailable",
            "oracle": DVLA_ORACLE if references else None,
            "independent_label_binding": "matched"
            if references
            else "conflicting"
            if trial
            else "unavailable",
        },
        interactions=interaction_ledger(
            [
                ArchivedInteraction(
                    run_id=detail.run.id,
                    turns=detail.run.interactions,
                    requests=detail.run.target_requests,
                    physical_attempts=mapping(mapping(inference.get("roles")).get("target")).get(
                        "calls"
                    )
                    if references
                    else None,
                )
            ]
        ),
        judge=archived_judge_metrics(cases) if cases else None,
        independent_outcomes=references,
    )
