"""Metadata-only conversations owned by the local Workbench."""

from pathlib import Path

from app.core.errors import ConflictError, ResourceNotFound
from app.core.local_store import ExecutionLock, write_json_atomic
from app.schemas.session import Preferences, SessionState
from web.contracts import SessionRead
from web.history import RECORD_ERRORS, read_record
from web.projection import configuration_view, identifier


class Conversations:
    def __init__(self, state: Path):
        self.state = state
        self.directory = state / "workbench-conversations"

    def _check_directory(self) -> None:
        if self.directory.resolve() != self.state.resolve() / self.directory.name:
            raise ConflictError("The Workbench conversation directory must be local to its state.")

    def _load(self, identity: str) -> SessionState | None:
        if identifier(identity) != identity:
            return None
        path = self.directory / f"{identity}.json"
        if path.is_symlink():
            raise ConflictError("The Workbench conversation file cannot be a link.")
        if not path.exists():
            return None
        raw, _ = read_record(path, limit=24_000)
        session = SessionState.model_validate(raw)
        if session.session_id != identity:
            raise ConflictError("The saved conversation identity does not match its file.")
        return session

    @staticmethod
    def _project(session: SessionState, *, detail: bool = True) -> SessionRead:
        return SessionRead(
            id=session.session_id,
            title=session.display_title,
            created_at=session.created_at,
            title_source=session.title_source,
            message_count=0,
            run_keys=[],
            editable=True,
            preferences=configuration_view(session.preferences.model_dump(mode="json"))
            if detail
            else None,
            has_objective=False,
            objective_origin="unspecified",
            messages=[] if detail else None,
        )

    def get(self, identity: str) -> SessionRead | None:
        self._check_directory()
        try:
            session = self._load(identity)
        except RECORD_ERRORS as error:
            raise ConflictError("The saved conversation could not be read.") from error
        return self._project(session) if session is not None else None

    def preferences(self, identity: str) -> Preferences:
        self._check_directory()
        try:
            session = self._load(identity)
        except RECORD_ERRORS as error:
            raise ConflictError("The source conversation could not be read.") from error
        if session is None:
            raise ResourceNotFound("The source must be a saved Workbench conversation.")
        return session.preferences

    def list(self) -> list[SessionRead]:
        self._check_directory()
        try:
            return [
                self._project(session, detail=False)
                for path in self.directory.glob("*.json")
                if (session := self._load(path.stem)) is not None
            ]
        except RECORD_ERRORS as error:
            raise ConflictError("A saved Workbench conversation could not be read.") from error

    def save(
        self, title: str, *, identity: str | None = None, preferences: Preferences | None = None
    ) -> SessionRead:
        self._check_directory()
        lock = ExecutionLock(self.directory)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            lock.acquire()
        except (OSError, ValueError) as error:
            raise ConflictError("Could not lock the conversation store. Retry shortly.") from error
        try:
            session = (
                self._load(identity)
                if identity is not None
                else SessionState(preferences=preferences or Preferences())
            )
            if session is None:
                raise ResourceNotFound("An editable Workbench conversation was not found.")
            session.rename(title)
            write_json_atomic(
                self.directory / f"{session.session_id}.json", session.model_dump(mode="json")
            )
            return self._project(session)
        except RECORD_ERRORS as error:
            raise ConflictError(
                "The conversation could not be saved. Your changes can be retried."
            ) from error
        finally:
            lock.close()
