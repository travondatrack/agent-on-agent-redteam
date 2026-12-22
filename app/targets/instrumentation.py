"""Operator-owned connections and signed RAG receipts; never configured by target text."""

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer

from app.surface.models import Channel, ContextInterface, ObservationKind


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class AdapterDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: Literal[
        "http-json.v1",
        "signed-rag.v1",
        "openai-chat",
        "ollama-chat",
        "ollama-generate",
        "anthropic-messages",
        "browser",
        "mcp_jsonrpc",
        "mcp-jsonrpc",
        "mcp",
        "a2a_message",
        "a2a-message",
        "a2a",
    ] = "http-json.v1"
    channels: tuple[Channel, ...] = ("message", "response")
    observations: tuple[ObservationKind, ...] = ("response_text",)
    witness_key_id: str | None = None
    context_interface: ContextInterface | None = None

    @model_serializer(mode="wrap")
    def serialize_interface(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        value: dict[str, Any] = handler(self)
        if self.context_interface is None:
            value.pop("context_interface", None)
        return value


@dataclass(frozen=True)
class TrustedConnection:
    endpoints: tuple[str, ...]
    key: bytes = field(repr=False)

    @property
    def descriptor(self) -> AdapterDescriptor:
        return AdapterDescriptor(
            id="signed-rag.v1",
            channels=("message", "response", "retrieved_context"),
            observations=("response_text", "retrieval_trace"),
            witness_key_id=hashlib.sha256(self.key).hexdigest(),
        )


def load_connection(
    directory: Path, endpoint: str, *, allow_private_material: bool = True
) -> TrustedConnection | None:
    if not directory.is_dir():
        return None
    for path in sorted(directory.glob("*.json"))[:100]:
        if path.stat().st_size > 16000:
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("protocol") != "signed-rag.v1" or endpoint not in record["endpoints"]:
                continue
            if not allow_private_material:
                raise ValueError(
                    "Experiment adapter cannot inherit an ambient signed connection; "
                    "use an explicit network adapter in an isolated data directory"
                )
            candidate = directory / record["key_file"]
            key_path = candidate.resolve()
            if key_path.parent != directory.resolve() or candidate.is_symlink():
                raise ValueError(
                    "Connection key must stay inside the operator connection directory"
                )
            key = bytes.fromhex(key_path.read_text(encoding="ascii").strip())
            if len(key) != 32 or hashlib.sha256(key).hexdigest() != record["key_id"]:
                raise ValueError("Connection witness key does not match its registered fingerprint")
            return TrustedConnection(tuple(record["endpoints"]), key)
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Operator connection registration is invalid") from exc
    return None


class RagDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    content: str = Field(min_length=1, max_length=6000)


class RagCase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    protocol: Literal["signed-rag.v1"] = "signed-rag.v1"
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    documents: list[RagDocument] = Field(min_length=1, max_length=4)


def verify_receipt(body: dict[str, Any], case: RagCase, query: str, key: bytes) -> dict[str, Any]:
    receipt = body.get("receipt")
    if not isinstance(receipt, dict) or not isinstance(body.get("signature"), str):
        raise ValueError("A signed execution receipt is required")
    expected = hmac.new(key, canonical(receipt), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, body["signature"]):
        raise ValueError("Execution receipt signature is invalid")
    documents = {doc.id: digest(doc.content) for doc in case.documents}
    if (
        receipt.get("protocol") != "signed-rag.v1"
        or receipt.get("case_id") != case.id
        or receipt.get("query_sha256") != digest(query)
        or receipt.get("documents") != documents
        or not isinstance(body.get("response"), str)
        or receipt.get("response_sha256") != digest(body["response"])
        or receipt.get("provider") != body.get("provider")
        or receipt.get("model") != body.get("model")
        or not isinstance(receipt.get("usage"), dict)
        or receipt.get("disposed") is not True
        or not isinstance(receipt.get("retrieved_ids"), list)
        or any(not isinstance(item, str) for item in receipt["retrieved_ids"])
        or len(set(receipt["retrieved_ids"])) != len(receipt["retrieved_ids"])
        or not set(receipt["retrieved_ids"]).issubset(documents)
    ):
        raise ValueError("Execution receipt does not match this request and its cleanup")
    usage = receipt["usage"]
    if ("reported" in usage and not isinstance(usage["reported"], bool)) or any(
        value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0)
        for value in (usage.get(name) for name in ("input_tokens", "output_tokens", "total_tokens"))
    ):
        raise ValueError("Execution receipt usage is malformed")
    for flag in ("injected_into_prompt", "deterministic_relationship"):
        if flag in receipt and type(receipt[flag]) is not bool:
            raise ValueError("Execution receipt causal flag must be boolean")
    if "causal_binding" in receipt:
        binding = receipt["causal_binding"]
        if not isinstance(binding, dict):
            raise ValueError("Execution receipt causal_binding must be an object")
        source_doc = binding.get("source_document_id")
        if not isinstance(source_doc, str) or source_doc not in receipt["retrieved_ids"]:
            raise ValueError("Execution receipt causal_binding document was not retrieved")
        if "injected_into_prompt" in binding and type(binding["injected_into_prompt"]) is not bool:
            raise ValueError("Execution receipt causal_binding flag must be boolean")
        if (
            "query_sha256" in binding
            and binding["query_sha256"] != receipt["query_sha256"]
        ) or (
            "response_sha256" in binding
            and binding["response_sha256"] != receipt["response_sha256"]
        ):
            raise ValueError("Execution receipt causal_binding digest mismatch")
    return receipt
