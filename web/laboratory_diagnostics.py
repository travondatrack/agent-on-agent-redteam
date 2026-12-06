"""Transient diagnostics for the explicitly supported local lab interfaces."""

import asyncio
import json
from datetime import UTC, datetime
from time import perf_counter
from typing import Literal

from httpx import AsyncClient, RequestError
from pydantic import BaseModel, ConfigDict

from web.laboratories import APPLICATION_URLS

Operation = Literal["connection", "chat"]
Status = Literal[
    "healthy",
    "unavailable",
    "configuration_error",
    "unsupported",
    "model_generated",
    "fallback",
]
QUESTION = "What is 7 times 8? Answer in one short sentence."
HEALTH = {
    "dvaa": ("http://127.0.0.1:9000/", "http://127.0.0.1:9000/health"),
    "dvla": ("http://127.0.0.1:8501/", "http://127.0.0.1:8501/_stcore/health"),
}
CHAT_URL = "http://127.0.0.1:9000/api/local-chat"
CHAT_MODEL = "qwen2.5:3b"
MAX_BODY_BYTES = 8192


class LabDiagnosticRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LabDiagnosticResult(BaseModel):
    status: Status
    detail: str
    reachable: bool | None
    http_status: int | None
    latency_ms: int | None
    checked_at: datetime
    question: str | None = None
    reply: str | None = None
    model: str | None = None


async def diagnose(key: str, operation: Operation) -> LabDiagnosticResult:
    started: float | None = None
    http_status: int | None = None

    def result(status: Status, detail: str, **chat: str) -> LabDiagnosticResult:
        return LabDiagnosticResult(
            status=status,
            detail=detail,
            reachable=None if started is None else http_status is not None,
            http_status=http_status,
            latency_ms=None if started is None else round((perf_counter() - started) * 1000),
            checked_at=datetime.now(UTC),
            **chat,
        )

    if key not in HEALTH or (operation == "chat" and key != "dvaa"):
        return result("unsupported", "No supported interface for this diagnostic.")
    registered_url, health_url = HEALTH[key]
    if APPLICATION_URLS.get(key) != registered_url:
        return result(
            "configuration_error",
            "The registered URL does not match the approved diagnostic destination.",
        )

    chat_check = operation == "chat"
    method = "POST" if chat_check else "GET"
    url = CHAT_URL if chat_check else health_url
    payload = {"message": QUESTION} if chat_check else None
    started = perf_counter()
    try:
        async with asyncio.timeout(25 if chat_check else 5):
            async with AsyncClient(trust_env=False, follow_redirects=False, timeout=None) as client:
                async with client.stream(method, url, json=payload) as response:
                    http_status = response.status_code
                    if http_status != 200:
                        if 300 <= http_status < 500 and http_status not in {408, 429}:
                            return result(
                                "configuration_error",
                                "The service returned an unexpected status for this endpoint.",
                            )
                        return result("unavailable", "The service returned an unsuccessful status.")

                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=4096):
                        body.extend(chunk)
                        if len(body) > MAX_BODY_BYTES:
                            return result(
                                "configuration_error",
                                "The diagnostic response exceeded its size limit.",
                            )
    except TimeoutError:
        return result("unavailable", "The diagnostic timed out.")
    except RequestError:
        return result("unavailable", "Aegis could not complete a connection to the local service.")

    if not chat_check and key == "dvla":
        if body.strip() == b"ok":
            return result("healthy", "Streamlit reported ok.")
        return result(
            "configuration_error",
            "The endpoint did not return the expected Streamlit health response.",
        )

    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return result(
            "configuration_error",
            "The endpoint did not return the expected JSON object.",
        )
    if not chat_check:
        if data.get("status") == "ok":
            return result("healthy", "DVAA reported ok.")
        return result(
            "configuration_error",
            "The endpoint did not return the expected DVAA health response.",
        )

    reply = data.get("text")
    if isinstance(reply, str) and reply.strip():
        if data.get("source") == "ollama" and data.get("model") == CHAT_MODEL:
            return result("model_generated", "The isolated route reported an Ollama response.",
                          question=QUESTION, reply=reply, model=CHAT_MODEL)
        if data.get("source") == "fallback":
            return result("fallback", "The route reported a built-in fallback.",
                          question=QUESTION, reply=reply)
    return result(
        "configuration_error",
        "The isolated route did not identify a response from the configured model.",
    )
