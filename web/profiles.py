"""Read legacy CLI profiles and manage disposable preferences in a separate file."""

from pathlib import Path

from app.core.errors import ConflictError, ResourceNotFound
from app.core.local_store import ExecutionLock, write_json_atomic
from app.schemas.session import Preferences
from web.contracts import ProfileRead
from web.history import RECORD_ERRORS, read_record
from web.projection import code, configuration_view, mapping


class Profiles:
    def __init__(self, directory: Path, legacy_directory: Path | None):
        self.directory = directory
        self.path = directory / "profiles.json"
        self.legacy = legacy_directory / "profiles.json" if legacy_directory else None

    @staticmethod
    def read(path: Path | None) -> dict:
        if path is None or not path.exists():
            return {}
        return read_record(path, limit=2_000_000)[0]

    def list(self) -> list[ProfileRead]:
        views = []
        for name, item in self.read(self.legacy).items():
            item = mapping(item)
            if not item:
                continue
            spec = mapping(item.get("specification")) or item
            provenance = mapping(item.get("objective_provenance"))
            # Some older stores wrapped the specification and recorded origin beside it.
            origin = code(provenance.get("origin") or item.get("objective_origin"))
            inherited = provenance.get("inherited", item.get("objective_inherited"))
            views.append(
                ProfileRead(
                    name=name,
                    preferences=configuration_view(spec),
                    editable=False,
                    has_objective=bool(spec.get("objective")),
                    objective_origin=origin or "unspecified",
                    objective_inherited=inherited if type(inherited) is bool else None,
                )
            )
        for name, item in self.read(self.path).items():
            views.append(
                ProfileRead(
                    name=name,
                    preferences=mapping(item),
                    editable=True,
                    has_objective=False,
                    objective_origin="unspecified",
                )
            )
        return sorted(views, key=lambda item: item.name.casefold())

    def mutate(self, name: str, preferences: Preferences | None, *, create: bool = False) -> None:
        lock = ExecutionLock(self.directory)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            lock.acquire()
        except OSError as error:
            raise ConflictError(
                "The profile store could not be opened for saving. Retry shortly."
            ) from error
        except ValueError as error:
            raise ConflictError("Another workbench is saving profiles. Retry shortly.") from error
        try:
            current = self.read(self.path)
            existing = next((key for key in current if key.casefold() == name.casefold()), None)
            if create:
                if existing is not None or any(
                    key.casefold() == name.casefold() for key in self.read(self.legacy)
                ):
                    raise ConflictError("A profile with this name already exists.")
            elif existing is None:
                raise ResourceNotFound("An editable profile with this name does not exist.")
            if preferences is None:
                del current[existing]
            else:
                current[existing or name] = preferences.model_dump(mode="json")
            write_json_atomic(self.path, current)
        except RECORD_ERRORS as error:
            raise ConflictError("The profile store could not be updated.") from error
        finally:
            lock.close()
