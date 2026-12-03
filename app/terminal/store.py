import json
import os
from pathlib import Path
from typing import Any

from app.core.local_store import ExecutionLock as ExecutionLock
from app.core.local_store import write_json_atomic
from app.schemas.session import SessionState, TestSpecification


class SessionStore:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700 if os.name != "nt" else 0o777)
        self.sessions = self.root / "sessions"
        self.sessions.mkdir(exist_ok=True, mode=0o700 if os.name != "nt" else 0o777)

    write_json = staticmethod(write_json_atomic)

    def save(self, state: SessionState) -> None:
        state.ensure_title()
        self.write_json(self.sessions / f"{state.session_id}.json", state.model_dump(mode="json"))
        self.write_json(self.root / "last-session.json", {"session_id": state.session_id})

    def load(self, identity: str) -> SessionState:
        if identity == "last":
            identity = json.loads((self.root / "last-session.json").read_text(encoding="utf-8"))[
                "session_id"
            ]
        paths = [
            path for path in self.sessions.glob("*.json") if path.stem.startswith(identity.lower())
        ]
        matches = [
            SessionState.model_validate_json(path.read_text(encoding="utf-8")) for path in paths
        ]
        if not paths:
            matches = [
                state
                for state in self.list_sessions()
                if state.display_title.casefold() == identity.casefold()
            ]
        if len(matches) != 1:
            raise ValueError("Conversation không tồn tại hoặc tên/ID chưa duy nhất; xem /sessions")
        state = matches[0]
        state.ensure_title()
        return state

    def list_sessions(self) -> list[SessionState]:
        states = [
            SessionState.model_validate_json(path.read_text(encoding="utf-8"))
            for path in self.sessions.glob("*.json")
        ]
        for state in states:
            state.ensure_title()
        return sorted(states, key=lambda state: state.created_at, reverse=True)

    def transcript_title(self, run_id: str) -> str:
        for state in self.list_sessions():
            if title := state.transcript_titles.get(run_id):
                return title
        return f"Transcript · {run_id[:8]}"

    def profiles(self) -> dict[str, Any]:
        path = self.root / "profiles.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def save_profile(self, name: str, specification: TestSpecification) -> None:
        profiles = self.profiles()
        profiles[name.casefold()] = specification.model_dump(mode="json")
        self.write_json(self.root / "profiles.json", profiles)

    def load_profile(self, name: str) -> TestSpecification:
        try:
            return TestSpecification.model_validate(self.profiles()[name.casefold()])
        except KeyError:
            raise ValueError(f"Chưa có profile {name!r}; dùng /profile save TÊN") from None
