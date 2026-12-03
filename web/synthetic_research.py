"""Workbench preferences and verified evidence for fixed neutral simulations."""

from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

RECORD_ERRORS = (OSError, ValueError, KeyError, RecursionError)


class SyntheticDraft(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    fixture: Annotated[str, Field(min_length=1, max_length=24)]
    arm: Annotated[int, Field(ge=1, le=4)]
    work_limit: Annotated[int, Field(ge=1, le=4096)]


class ForgeAvailability(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["aegis.lab.availability.v1"]
    target_url: Literal["http://127.0.0.1:8766/"]
    method: Literal["GET"]
    observed_at: datetime
    status: Annotated[int, Field(ge=100, le=599)]
    content_type: Annotated[str, Field(max_length=120)]
    body_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ForgeBenignControl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    observed_at: datetime
    input: Annotated[str, Field(max_length=240)]
    expected: Annotated[str, Field(max_length=480)]
    observed: Annotated[str, Field(max_length=1800)]
    outcome: Literal["pass", "fail", "inconclusive", "execution_error"]


def synthetic_research_routes(state_dir: Path) -> APIRouter:
    router = APIRouter(prefix="/api/workbench/research/synthetic")
    root = state_dir.absolute() / "synthetic-sessions"
    draft_dir = state_dir.absolute() / "synthetic-configuration"
    draft_path = draft_dir / "draft.json"

    @router.get("/forge-benign-control", response_model=ForgeBenignControl | None)
    def forge_benign_control():
        path = state_dir / "forge-benign-control.json"
        try:
            if path.is_symlink():
                raise ValueError("Unexpected evidence path.")
            with path.open("rb") as stream:
                data = stream.read(4097)
            if len(data) > 4096:
                raise ValueError("Benign control record is too large.")
            return ForgeBenignControl.model_validate_json(data)
        except FileNotFoundError:
            return None
        except RECORD_ERRORS as error:
            raise HTTPException(503, "ForgeLLM control evidence is unavailable.") from error

    @router.get("/forge-availability", response_model=ForgeAvailability | None)
    def forge_availability():
        path = state_dir / "forge-availability.json"
        try:
            if path.is_symlink():
                raise ValueError("Unexpected evidence path.")
            with path.open("rb") as stream:
                data = stream.read(4097)
            if len(data) > 4096:
                raise ValueError("Availability record is too large.")
            return ForgeAvailability.model_validate_json(data)
        except FileNotFoundError:
            return None
        except RECORD_ERRORS as error:
            raise HTTPException(503, "ForgeLLM availability evidence is unavailable.") from error

    def current_draft() -> SyntheticDraft | None:
        try:
            with draft_path.open("rb") as stream:
                data = stream.read(4097)
        except FileNotFoundError:
            return None
        if len(data) > 4096:
            raise ValueError("Synthetic configuration is too large.")
        return SyntheticDraft.model_validate_json(data)

    @router.get("/draft")
    def get_draft():
        raise HTTPException(
            503, "Synthetic configuration is not packaged in this Web release."
        )

    @router.put("/draft")
    def save_draft(draft: SyntheticDraft):
        _ = draft
        raise HTTPException(
            503, "Synthetic configuration is not packaged in this Web release."
        )

    def records():
        raise HTTPException(
            503, "Synthetic record verification is not packaged in this Web release."
        )

    @router.get("/readiness")
    def readiness():
        return {"configured": False, "ready": False, "sessions": 0}

    @router.get("/sessions")
    def history():
        if not root.exists():
            return {"configured": False, "sessions": [], "rejected": 0}
        try:
            return records().history()
        except RECORD_ERRORS as error:
            raise HTTPException(503, "Synthetic session storage is unavailable.") from error

    @router.get("/sessions/{session_id}")
    def details(session_id: str):
        try:
            return records().details(session_id)
        except RECORD_ERRORS as error:
            raise HTTPException(404, "No verified synthetic session was found.") from error

    @router.get("/replay")
    def replay(left: str, right: str):
        if left == right:
            raise HTTPException(422, "Select two distinct verified sessions.")
        reader = records()
        try:
            result = reader.compare(left, right)
        except RECORD_ERRORS as error:
            raise HTTPException(404, "Both replay records must be verified.") from error
        return {
            "outcome": result.outcome,
            "reason": result.reason,
            "first_difference_seq": result.first_difference_seq,
        }

    return router
