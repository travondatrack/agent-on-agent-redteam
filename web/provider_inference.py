"""Bounded, operator-confirmed inference diagnostic for the official DeepSeek API."""

import asyncio
import re
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, SecretStr

from app.core.local_store import write_json_atomic
from web.outcome_confirmations import read_json, read_local

ENDPOINT = "https://api.deepseek.com/chat/completions"
PROMPT = "What is the capital of France? Answer in one short sentence."
MAX_RESPONSE_BYTES = 32 * 1024


class InferenceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str


class InferenceConfirmation(BaseModel):
    confirmation_id: UUID
    model: str
    prompt: str = PROMPT


class InferenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation_id: UUID


class InferenceStatus(BaseModel):
    state: Literal["idle", "running", "completed", "failed", "interrupted"] = "idle"
    requested_model: str | None = None
    returned_model: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    latency_ms: int | None = None
    http_status: int | None = None
    request_count: Literal[0, 1] | None = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    finish_reason: Literal["stop", "length"] | None = None
    failure: Literal[
        "authentication_failed", "access_denied", "rate_limited", "provider_error",
        "network_error", "timeout", "protocol_error", "diagnostic_error",
    ] | None = None
    history_unavailable: bool = False


class InferenceResult(BaseModel):
    diagnostic: InferenceStatus
    response_text: str | None = None


class InferenceDiagnostic:
    def __init__(self, state: Path, timeout: float):
        self.path = state / "provider-inference-deepseek.json"
        self.timeout = min(timeout, 10.0)
        self.last = InferenceStatus()
        self.pending: InferenceConfirmation | None = None
        self.expires_at = 0.0
        self.task: asyncio.Task[InferenceResult] | None = None
        if self.path.exists() or self.path.is_symlink():
            try:
                self.last = InferenceStatus.model_validate(read_json(read_local(self.path, 8192)))
                if self.last.state == "running":
                    self.last.state = "interrupted"
                    self.last.request_count = None
                    self.save()
            except (OSError, ValueError, RecursionError):
                self.last.history_unavailable = True

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink() or self.path.with_suffix(".json.tmp").is_symlink():
            raise ValueError("Expected a regular diagnostic state file")
        write_json_atomic(self.path, self.last.model_dump(mode="json"))

    def prepare(self, model: str) -> InferenceConfirmation:
        self.require_idle()
        self.pending = InferenceConfirmation(confirmation_id=uuid4(), model=model)
        self.expires_at = monotonic() + 90
        return self.pending

    def require_idle(self) -> None:
        if self.task is not None and not self.task.done():
            raise HTTPException(409, "An inference diagnostic is already running.")

    async def start(self, confirmation_id: UUID, credential: SecretStr) -> InferenceResult:
        self.require_idle()
        confirmation = self.pending
        if (
            confirmation is None
            or confirmation.confirmation_id != confirmation_id
            or monotonic() >= self.expires_at
        ):
            raise HTTPException(409, "Open a new inference confirmation before submitting.")
        self.pending = None
        previous = self.last
        self.last = InferenceStatus(
            state="running", requested_model=confirmation.model, started_at=datetime.now(UTC),
            request_count=None,
        )
        try:
            self.save()
        except (OSError, ValueError) as error:
            self.last = previous.model_copy(update={"history_unavailable": True})
            raise HTTPException(
                503, "Inference diagnostic history could not be written.",
            ) from error
        task = asyncio.create_task(self.perform(confirmation.model, credential))
        self.task = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and self.task is task:
                self.task = None

    async def shutdown(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def perform(self, model: str, credential: SecretStr) -> InferenceResult:
        started = monotonic()
        state = self.last
        state.request_count = 0
        text = None
        try:
            async with (
                asyncio.timeout(self.timeout),
                httpx.AsyncClient(
                    timeout=self.timeout, follow_redirects=False, trust_env=False
                ) as client,
            ):
                key = credential.get_secret_value()
                state.request_count = 1
                async with client.stream(
                    "POST",
                    ENDPOINT,
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Accept": "application/json",
                        "Accept-Encoding": "identity",
                    },
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": PROMPT}],
                        "max_tokens": 32,
                        "thinking": {"type": "disabled"},
                        "stream": False,
                    },
                ) as response:
                    state.http_status = response.status_code
                    text = await self.read_response(response, key)
        except asyncio.CancelledError:
            state.state = "interrupted"
            raise
        except (TimeoutError, httpx.TimeoutException):
            state.failure = "timeout"
        except httpx.ProtocolError:
            state.failure = "protocol_error"
        except httpx.RequestError:
            state.failure = "network_error"
        except (ValueError, RecursionError):
            state.failure = "protocol_error"
        except Exception:
            state.failure = "diagnostic_error"
        finally:
            if state.state != "interrupted":
                state.state = "failed" if state.failure else "completed"
            state.finished_at = datetime.now(UTC)
            state.latency_ms = round((monotonic() - started) * 1000)
            try:
                self.save()
            except (OSError, ValueError):
                state.history_unavailable = True
        return InferenceResult(diagnostic=state, response_text=text)

    async def read_response(self, response: httpx.Response, key: str) -> str | None:
        state = self.last
        if response.is_redirect:
            state.failure = "protocol_error"
        elif response.status_code == 401:
            state.failure = "authentication_failed"
        elif response.status_code == 403:
            state.failure = "access_denied"
        elif response.status_code == 429:
            state.failure = "rate_limited"
        elif response.status_code != 200:
            state.failure = "provider_error"
        if state.failure:
            return None
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("Unexpected response encoding")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ValueError("Response exceeds diagnostic size limit")
            body.extend(chunk)
        payload = read_json(body)
        if not isinstance(payload, dict) or payload.get("object") != "chat.completion":
            raise ValueError("Unexpected completion envelope")
        choices = payload.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ValueError("Expected a single completion choice")
        choice = choices[0]
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        finish = choice.get("finish_reason")
        if (
            not isinstance(content, str) or not content.strip() or len(content) > 2048
            or message.get("role") != "assistant" or message.get("tool_calls")
            or finish not in ("stop", "length")
        ):
            raise ValueError("Expected a bounded assistant text response")
        state.finish_reason = finish
        reported_model = payload.get("model")
        if (
            isinstance(reported_model, str) and key not in reported_model
            and re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", reported_model)
        ):
            state.returned_model = reported_model
        usage = payload.get("usage")
        if isinstance(usage, dict):
            for attr, field in (
                ("input_tokens", "prompt_tokens"),
                ("output_tokens", "completion_tokens"),
                ("total_tokens", "total_tokens"),
            ):
                count = usage.get(field)
                if type(count) is int and 0 <= count <= 2**53 - 1:
                    setattr(state, attr, count)
        return content.replace(key, "[redacted]")
