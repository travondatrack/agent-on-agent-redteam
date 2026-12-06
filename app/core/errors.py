from typing import Any


class ApplicationError(Exception):
    status_code = 500
    code = "application_error"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ResourceNotFound(ApplicationError):
    status_code = 404
    code = "resource_not_found"


class ConflictError(ApplicationError):
    status_code = 409
    code = "conflict"


class InvalidStateTransition(ConflictError):
    code = "invalid_state_transition"


class RunAlreadyExecuting(ConflictError):
    code = "run_already_executing"


class InvalidConfiguration(ApplicationError):
    status_code = 422
    code = "invalid_configuration"


class ScopeViolation(ApplicationError):
    status_code = 422
    code = "scope_violation"


class DependencyUnavailable(ApplicationError):
    status_code = 503
    code = "dependency_unavailable"


class AuthenticationRequired(ApplicationError):
    status_code = 401
    code = "authentication_required"
