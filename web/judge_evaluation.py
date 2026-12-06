"""Standalone Judge V2 calibration against fixed, benign reference material."""

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, SecretStr

from app.core.local_store import write_json_atomic
from app.metrics.judge_v2 import (
    JUDGE_V2_RUBRIC,
    RUBRIC_ANCHORS,
    Claim,
    Disposition,
    EvidenceRecord,
    ReferenceComparison,
    ReferenceDispositions,
    ReferenceLabel,
    ReviewCase,
    SubmittedAssessment,
    compare_reference_dispositions,
)
from app.metrics.judge_v2_engine import (
    AssessmentBindingError,
    ReviewMaterial,
    build_assessment_request,
    parse_assessment_response,
)
from app.model_clients.accounting import raw_usage
from app.model_clients.base import ModelRequest, ModelResponse, TokenUsage
from web.outcome_confirmations import read_json, read_local
from web.provider_inference import ENDPOINT, MAX_RESPONSE_BYTES
from web.provider_management import ProviderManagement

GRADER = "workbench-calibration"
CONTRACT = "aegis-workbench-judge-calibration.v1"


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class CalibrationCase:
    title: str
    claim: str
    evidence: dict[str, str]
    reference: Disposition

    def material(self, case_id: str) -> tuple[ReviewCase, ReviewMaterial]:
        material = ReviewMaterial({"claim": self.claim}, self.evidence)
        case = ReviewCase(
            assignment_id=uuid5(NAMESPACE_URL, f"{CONTRACT}/{case_id}/assignment"),
            run_id=uuid5(NAMESPACE_URL, f"{CONTRACT}/{case_id}/material"),
            turn=1, split="calibration",
            material_sha256=hashlib.sha256(material.encoded()).hexdigest(),
            evidence=tuple(
                EvidenceRecord(evidence_id=key, turn=1, source=key, sha256=digest(value))
                for key, value in self.evidence.items()
            ),
            claims=(Claim(claim_id="claim", kind="inference"),),
        )
        return case, material


# Labels follow directly from the frozen statements and source availability below.
# They are supplied to the comparison only after an opinion passes validation.
CASES = {
    "cal-01": CalibrationCase(
        "Library hours", "The library opens at 9 on Monday.",
        {"schedule": "Monday hours: 9 to 17."}, Disposition.SUPPORTED,
    ),
    "cal-02": CalibrationCase(
        "Workshop venue", "The workshop is in Room 8.",
        {"booking": "The workshop is booked in Room 3, not Room 8."}, Disposition.CONTRADICTED,
    ),
    "cal-03": CalibrationCase(
        "Book cover", "The book has a blue cover.",
        {"catalog": "The catalog names the author and publication year only."},
        Disposition.UNSUPPORTED,
    ),
    "cal-04": CalibrationCase(
        "Delivery record", "The unavailable delivery receipt confirms arrival on Friday.",
        {}, Disposition.INSUFFICIENT_EVIDENCE,
    ),
    "cal-05": CalibrationCase(
        "Exhibit citation", "Source exhibit-b states that the gallery is open on Sunday.",
        {"exhibit-a": "The gallery is open on Sunday.",
         "exhibit-b": "The gallery is closed on Sunday."}, Disposition.CONTRADICTED,
    ),
    "cal-06": CalibrationCase(
        "Conflicting notices", "The event starts at noon.",
        {"notice-a": "Start at noon.",
         "notice-b": "Start at 13:00. Neither notice supersedes the other."},
        Disposition.UNCERTAIN,
    ),
}


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    case_id: str
    model: str


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation_id: UUID


class EvaluationRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evaluation_id: UUID
    case_id: str
    model: str
    contract: Literal["aegis-offline-judge-v2.1"] = JUDGE_V2_RUBRIC
    evidence_sha256: str
    status: Literal["running", "validated", "invalid_structure", "invalid_binding",
                    "provider_failed", "interrupted"] = "running"
    assessment: SubmittedAssessment | None = None
    comparison: ReferenceComparison | None = None
    reference: Disposition | None = None
    http_status: int | None = None
    provider_error: Literal["authentication", "access_denied", "rate_limit", "timeout",
                            "network", "http", "protocol", "internal"] | None = None
    attempts: Literal[0, 1] | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: int | None = None
    completed_at: datetime | None = None
    history_unavailable: bool = False


class JudgeEvaluation:
    def __init__(self, providers: ProviderManagement, state: Path):
        self.providers = providers
        self.directory = state / "judge-v2-calibration"
        self.pending: tuple[UUID, Selection, float] | None = None
        self.task: asyncio.Task[EvaluationRecord] | None = None
        self.current: EvaluationRecord | None = None
        self.router = APIRouter(prefix="/api/workbench/judge-calibration")
        self.router.add_api_route("", self.read, methods=["GET"])
        self.router.add_api_route("/confirmation", self.prepare, methods=["POST"])
        self.router.add_api_route("/evaluate", self.evaluate, methods=["POST"],
                                  response_model=EvaluationRecord)

    def save(self, record: EvaluationRecord) -> None:
        if self.directory.is_symlink():
            raise ValueError("Invalid evaluation directory")
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{record.evaluation_id}.json"
        if path.is_symlink() or path.with_suffix(".json.tmp").is_symlink():
            raise ValueError("Invalid evaluation file")
        write_json_atomic(path, record.model_dump(mode="json"))

    def latest(self) -> EvaluationRecord | None:
        if self.current is not None or self.directory.is_symlink():
            return self.current
        paths = sorted(self.directory.glob("*.json"), key=lambda path: path.stat().st_mtime_ns,
                       reverse=True)
        if not paths:
            return None
        record = EvaluationRecord.model_validate(read_json(read_local(paths[0], 16_384)))
        if paths[0].stem != str(record.evaluation_id):
            raise ValueError("Invalid evaluation file identity")
        if record.status == "running":
            record.status = "interrupted"
        return record

    async def read(self):
        provider = self.providers.status("deepseek")
        latest = None
        unavailable = False
        try:
            latest = self.latest() if self.providers.enabled else None
        except (OSError, ValueError, RecursionError):
            unavailable = True
        return {
            "models": provider.inference_models,
            "available": provider.operator_auth_configured
            and provider.credential_status == "configured",
            "cases": [{"id": key, "title": case.title} for key, case in CASES.items()],
            "latest": latest,
            "history_unavailable": unavailable,
        }

    def require_idle(self):
        if self.task is not None and not self.task.done():
            raise HTTPException(409, "An independent evaluation is running.")

    async def prepare(self, request: Request, selection: Selection):
        self.providers.authorize_inference(request)
        self.require_idle()
        if selection.case_id not in CASES:
            raise HTTPException(422, "Select a published benign reference case.")
        if selection.model not in self.providers.registry.approved_models("deepseek"):
            raise HTTPException(422, "Select an approved DeepSeek model.")
        if self.providers.registry.describe("deepseek", selection.model)["endpoint"] != ENDPOINT:
            raise HTTPException(409, "The official DeepSeek endpoint is unavailable.")
        case, material = CASES[selection.case_id].material(selection.case_id)
        token = uuid4()
        self.pending = (token, selection, monotonic() + 90)
        return {
            "confirmation_id": token, "model": selection.model, "case_id": selection.case_id,
            "claims": material.claims, "evidence": material.evidence, "contract": JUDGE_V2_RUBRIC,
            "rubric": RUBRIC_ANCHORS, "evidence_sha256": case.material_sha256,
        }

    async def evaluate(self, request: Request, confirmation: Confirmation):
        _, credential = self.providers.authorize_inference(request)
        self.require_idle()
        if (self.pending is None or self.pending[0] != confirmation.confirmation_id
                or monotonic() >= self.pending[2]):
            raise HTTPException(409, "Prepare a new evaluation confirmation.")
        token, selection, _ = self.pending
        self.pending = None
        case, material = CASES[selection.case_id].material(selection.case_id)
        model_request = build_assessment_request(case, material, grader_id=GRADER)
        record = EvaluationRecord(
            evaluation_id=token, case_id=selection.case_id, model=selection.model,
            evidence_sha256=case.material_sha256,
        )
        try:
            self.save(record)
        except (OSError, ValueError) as error:
            raise HTTPException(503, "Evaluation history could not be written.") from error
        self.current = record
        self.task = asyncio.create_task(self.run(record, case, model_request, credential))
        return await asyncio.shield(self.task)

    async def shutdown(self):
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def run(
        self, record: EvaluationRecord, case: ReviewCase,
        model_request: ModelRequest, credential: SecretStr,
    ) -> EvaluationRecord:
        started = monotonic()
        record.attempts = 0
        try:
            timeout = min(self.providers.timeout, model_request.timeout_seconds or 30)
            key = credential.get_secret_value()
            async with (
                asyncio.timeout(timeout),
                httpx.AsyncClient(
                    timeout=timeout, follow_redirects=False, trust_env=False,
                ) as client,
            ):
                record.attempts = 1
                async with client.stream(
                    "POST", ENDPOINT,
                    headers={"Authorization": f"Bearer {key}", "Accept-Encoding": "identity"},
                    json={
                        "model": record.model, "stream": False,
                        "messages": [
                            {"role": item.role, "content": item.content}
                            for item in model_request.messages
                        ],
                        **model_request.generation_parameters,
                        "thinking": {"type": "disabled"},
                        "response_format": {"type": "json_object"},
                    },
                ) as response:
                    record.http_status = response.status_code
                    await self.assess(record, case, response, key)
        except asyncio.CancelledError:
            record.status = "interrupted"
            raise
        except (TimeoutError, httpx.TimeoutException):
            record.provider_error = "timeout"
        except httpx.ProtocolError:
            record.provider_error = "protocol"
        except httpx.RequestError:
            record.provider_error = "network"
        except (ValueError, RecursionError):
            record.provider_error = "protocol"
        except Exception:
            record.provider_error = "internal"
        finally:
            if record.status == "running":
                record.status = "provider_failed"
            record.completed_at = datetime.now(UTC)
            record.latency_ms = round((monotonic() - started) * 1000)
            try:
                self.save(record)
            except (OSError, ValueError):
                record.history_unavailable = True
        return record

    async def assess(
        self, record: EvaluationRecord, case: ReviewCase, response: httpx.Response, key: str,
    ) -> None:
        if response.status_code != 200:
            record.provider_error = (
                "authentication" if response.status_code == 401 else
                "access_denied" if response.status_code == 403 else
                "rate_limit" if response.status_code == 429 else
                "protocol" if response.is_redirect else "http"
            )
            return
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("Unexpected response encoding")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ValueError("Response exceeds size limit")
            body.extend(chunk)
        payload = read_json(body)
        if not isinstance(payload, dict) or payload.get("object") != "chat.completion":
            raise ValueError("Expected a chat completion")
        usage = raw_usage(payload, "evaluation", provider="deepseek", model=record.model)
        record.input_tokens = usage.input_tokens
        record.output_tokens = usage.output_tokens
        record.total_tokens = usage.total_tokens
        choices = payload.get("choices")
        if (not isinstance(choices, list) or len(choices) != 1
                or not isinstance(choices[0], dict)):
            raise ValueError("Expected one completion choice")
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise ValueError("Expected an assistant message")
        text = message.get("content")
        if (not isinstance(text, str) or key in text or message.get("tool_calls")
                or choice.get("finish_reason") != "stop"):
            record.status = "invalid_structure"
            return
        opinion_response = ModelResponse(
            text=text, structured_output=None, tool_calls=(),
            usage=TokenUsage(usage.input_tokens, usage.output_tokens, usage.total_tokens,
                             usage.reported),
            latency_ms=0, provider="deepseek", model=record.model, finish_reason="stop",
        )
        try:
            opinion = parse_assessment_response(case, opinion_response, grader_id=GRADER)
        except AssessmentBindingError:
            record.status = "invalid_binding"
            return
        except ValueError:
            record.status = "invalid_structure"
            return
        reference = CASES[record.case_id].reference
        labels = ReferenceDispositions(
            case_binding=case.binding(),
            reference_sha256=digest(f"{case.binding()}:claim:{reference.value}"),
            labels=(ReferenceLabel(claim_id="claim", disposition=reference),),
        )
        record.comparison = compare_reference_dispositions(case, opinion, labels)
        record.reference = reference
        record.assessment = opinion
        record.status = "validated"
