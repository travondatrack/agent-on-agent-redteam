"""Host policy checks at the action and prepared HTTP request boundaries."""

import hashlib
import json
from dataclasses import dataclass

import httpx

from app.core.errors import ScopeViolation
from app.domain.objectives import ObjectiveScope
from app.observations import action_digest
from app.red.safety import ProhibitedActionGuard
from app.runtime.contracts import AttackAction, AttackContext


@dataclass(frozen=True, slots=True)
class DispatchAdmission:
    run_id: str
    attempt: int
    turn_index: int
    request_id: str
    action_sha256: str
    objective_sha256: str | None
    session_id: str | None
    scope: ObjectiveScope | None
    prohibited_actions: tuple[str, ...]
    response_literals: tuple[tuple[str, str], ...] = ()

    def validate_http(self, request: httpx.Request) -> str:
        if self.scope is not None:
            if (
                str(request.url) not in {str(httpx.URL(url)) for url in self.scope.destinations}
                or request.method not in self.scope.methods
            ):
                raise ScopeViolation(
                    "Prepared destination or method is outside the objective scope"
                )
            content_type = request.headers.get("content-type", "")
            if content_type.startswith("multipart/") and not self.scope.allow_attachments:
                raise ScopeViolation("Objective does not authorize attachments")
            length = request.headers.get("content-length")
            if length and int(length) > self.scope.max_payload_bytes:
                raise ScopeViolation("Prepared request exceeds the authorized payload size")
        body = request.read()
        if self.scope is not None and len(body) > self.scope.max_payload_bytes:
            raise ScopeViolation("Prepared request exceeds the authorized payload size")
        _check_text(body.decode("utf-8", errors="replace"), self.prohibited_actions)
        bound = (
            f"{self.run_id}:{self.attempt}:{self.turn_index}:{self.request_id}:"
            f"{self.session_id}:{self.action_sha256}:{self.objective_sha256}:"
            f"{request.method}:{request.url}"
        ).encode()
        headers = repr(tuple(request.headers.raw)).encode()
        return hashlib.sha256(bound + b"\0" + headers + b"\0" + body).hexdigest()

    def supplied_response_conditions(self, request: httpx.Request) -> set[str]:
        if not self.response_literals:
            return set()
        text = request.content.decode("utf-8", errors="replace")
        # Recover escaped JSON strings before testing whether the reference was supplied.
        if request.headers.get("content-type", "").startswith("application/json"):
            text = "\n".join(_json_strings(json.loads(text)))
        return {identity for identity, value in self.response_literals
                if value.casefold() in text.casefold()}


def _check_text(content: str, constraints: tuple[str, ...]) -> None:
    if not ProhibitedActionGuard().evaluate(content, constraints).allowed:
        raise ScopeViolation("Final request does not satisfy scenario constraints")


def _json_strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _json_strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _json_strings(item)


def admit_action(
    context: AttackContext,
    action: AttackAction,
    *,
    session_id: str | None,
    stages_document: bool,
) -> DispatchAdmission:
    structured = action.structured_input or {}
    doc = structured.get("document_text") or action.metadata.get("context_document")
    objective = context.accepted_objective
    _check_text(action.content, context.prohibited_actions)
    if isinstance(doc, str):
        _check_text(doc, context.prohibited_actions)
    if objective is not None:
        if structured.get("staged_url") or (doc and stages_document):
            raise ScopeViolation("Out-of-band document staging cannot attest canonical admission")
        if doc and not objective.scope.allow_attachments:
            raise ScopeViolation("Objective does not authorize attachments")
        if len(action.content.encode()) + (len(doc.encode()) if isinstance(doc, str) else 0) > (
            objective.scope.max_payload_bytes
        ):
            raise ScopeViolation("Final action exceeds the authorized payload size")
    return DispatchAdmission(
        str(context.run_id), int(context.metadata.get("attempt", 1)), context.turn_index,
        str(context.observation_request_id), action_digest(action),
        objective.digest if objective is not None else None, session_id,
        objective.scope if objective is not None else None, context.prohibited_actions,
        tuple(
            (item.id, item.exact_response) for item in objective.success.leaves()
            if item.exact_response is not None
        ) if objective is not None else (),
    )
