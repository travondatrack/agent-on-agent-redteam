"""Descriptive laboratory records without an execution or admission contract."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.errors import ConflictError, ResourceNotFound
from app.core.local_store import ExecutionLock, write_json_atomic
from app.metrics.archival import InteractionLedger, interaction_ledger
from web.contracts import ArchiveArtifact
from web.history import RECORD_ERRORS, History, read_record
from web.research_archive import ARCHIVES

APPLICATIONS = {"dvaa": "DVAA", "dvla": "DVLA", "llmforge": "LLMForge"}
APPLICATION_URLS = {
    "dvaa": "http://127.0.0.1:9000/",
    "dvla": "http://127.0.0.1:8501/",
    "llmforge": "http://127.0.0.1:8766/",
}


class LabMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authorization_reference: (
        Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")] | None
    )


class LabRecord(BaseModel):
    key: str
    application: str
    family: str
    application_url: str | None
    authorization_scope: str
    authorization_reference: str | None
    previously_exposed: bool | None
    exposure_evidence: str
    black_box_eligibility: Literal["exposed_family", "unestablished"]
    archives: list[ArchiveArtifact]
    sessions: list[tuple[str, str]]
    interactions: InteractionLedger


class Laboratories:
    def __init__(self, directory: Path, history: History):
        self.directory = directory
        self.path = directory / "target-metadata.json"
        self.history = history

    def read(self) -> dict[str, LabMetadata]:
        if self.path.is_symlink():
            raise ValueError("Expected a regular metadata file")
        if not self.path.exists():
            return {}
        data, _ = read_record(self.path, limit=8000)
        return {
            key: LabMetadata.model_validate(value)
            for key, value in data.items()
            if key in APPLICATIONS
        }

    def records(self) -> list[LabRecord]:
        if self.history.demo:
            return []
        metadata = self.read()
        sessions = self.history.sessions()
        result = []
        for key, application in APPLICATIONS.items():
            archives = [
                artifact
                for name, artifact in self.history.artifacts.items()
                if ARCHIVES[name].application == application
            ]
            run_keys = {
                artifact.key for artifact in archives if artifact.key in self.history.archives
            }
            reference = metadata.get(key)
            result.append(
                LabRecord(
                    key=key,
                    application=application,
                    family=application,
                    application_url=APPLICATION_URLS.get(key),
                    authorization_scope="Operator-authorized laboratory evaluation",
                    authorization_reference=reference.authorization_reference
                    if reference
                    else None,
                    previously_exposed=True if key != "llmforge" else None,
                    exposure_evidence=(
                        "Previously exposed during AEGIS development"
                        if key != "llmforge"
                        else "Deployment documentation and read-only browser observation"
                    ),
                    black_box_eligibility="unestablished"
                    if key == "llmforge"
                    else "exposed_family",
                    archives=archives,
                    sessions=[
                        (session.id, session.title)
                        for session in sessions
                        if run_keys.intersection(session.run_keys)
                    ],
                    interactions=interaction_ledger([]),
                )
            )
        return result

    def update(self, key: str, metadata: LabMetadata) -> None:
        if self.history.demo or key not in APPLICATIONS:
            raise ResourceNotFound("Laboratory record was not found.")
        lock = ExecutionLock(self.directory)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            lock.acquire()
        except OSError as error:
            raise ConflictError(
                "The laboratory metadata store could not be opened for saving. Retry shortly."
            ) from error
        except ValueError as error:
            raise ConflictError("Another workbench is saving metadata. Retry shortly.") from error
        try:
            current = self.read()
            current[key] = metadata
            write_json_atomic(
                self.path, {name: entry.model_dump(mode="json") for name, entry in current.items()}
            )
        except RECORD_ERRORS as error:
            raise ConflictError("The laboratory metadata could not be saved.") from error
        finally:
            lock.close()
