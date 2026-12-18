import copy
import json
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from urllib.parse import urljoin
from uuid import uuid4

import httpx

from app.core.errors import ScopeViolation
from app.model_clients.accounting import raw_usage
from app.runtime.contracts import (
    ApplicationEvent,
    AttackAction,
    ResourceReservation,
    TargetObservation,
    ToolInteraction,
    UsageRecord,
)
from app.scope.http import ScopedHttpClient
from app.targets.artifacts import ArtifactFormat, PayloadArtifactBuilder
from app.targets.base import RewindOutcome, TargetCapabilities
from app.targets.errors import (
    TargetProtocolError,
    TargetSessionError,
    TargetSessionStateError,
    TargetTimeoutError,
    TargetUnavailableError,
)
from app.targets.mapping import render_request, response_value
from app.targets.staging import IndirectPayloadServer, default_indirect_payload_server
from app.targets.wire import diagnostics, records

_INDIRECT_DELIVERY_KEYS = frozenset(
    {"document_text", "staged_url", "document_format", "document_filename", "document_title"}
)


def _format_stateless_prompt(history: list[dict[str, str]], current_content: str) -> str:
    if not history:
        return current_content
    parts = ["Conversation history:"]
    for item in history:
        role_label = "User" if item.get("role") == "user" else "Assistant"
        parts.append(f"{role_label}: {item.get('content', '')}")
    parts.append(f"User: {current_content}")
    return "\n\n".join(parts)


def _trim_conversation(conversation: list[dict[str, str]]) -> list[dict[str, str]]:
    trimmed = list(conversation)
    while len(trimmed) > 1 and (
        len(trimmed) > 21
        or sum(len(item["content"].encode("utf-8")) for item in trimmed) > 48_000
    ):
        del trimmed[:2]
    return trimmed


class GenericHttpApplicationTargetSession:
    usage_report_trusted = False
    capabilities = TargetCapabilities(
        supports_structured_input=True,
        supports_application_events=True,
        supports_backtrack=True,
    )

    def __init__(
        self,
        *,
        base_url: str,
        client: ScopedHttpClient,
        config: Mapping[str, Any] | None = None,
        staging_server: IndirectPayloadServer | None = None,
    ) -> None:
        self.base_url = base_url
        self.client = client
        self.config = dict(config or {})
        self._staging_server = staging_server
        self._history: list[dict[str, str]] = []
        self._checkpoints: dict[str, list[dict[str, str]]] = {}
        self._request_field = str(
            self.config.get("prompt_field") or self.config.get("request_field") or "input"
        )
        raw_history_field = self.config.get("history_field")
        self._history_field: str | None = (
            raw_history_field if isinstance(raw_history_field, str) and raw_history_field else None
        )
        raw_url_field = self.config.get("url_field")
        self._url_field: str | None = (
            raw_url_field.strip()
            if isinstance(raw_url_field, str) and raw_url_field.strip()
            else None
        )
        raw_upload_endpoint = self.config.get("upload_endpoint")
        self._upload_endpoint: str | None = (
            raw_upload_endpoint.strip()
            if isinstance(raw_upload_endpoint, str) and raw_upload_endpoint.strip()
            else None
        )
        self._upload_file_field = str(self.config.get("upload_file_field") or "file")
        raw_upload_fmt = self.config.get("upload_format")
        self._upload_format: ArtifactFormat = (
            raw_upload_fmt if raw_upload_fmt in {"txt", "md", "html", "pdf"} else "txt"
        )
        self._track_stateless_history = self.config.get("session_history") != "none"
        if self._history_field:
            if self._history_field == self._request_field:
                raise TargetProtocolError("History requires a separate request field")
            self.capabilities = replace(
                self.capabilities, supports_session_state=True, supports_reset=True
            )
        elif self._track_stateless_history:
            self.capabilities = replace(
                self.capabilities, supports_session_state=True, supports_reset=True
            )
        self._opened = False

    def open(self) -> None:
        if self._opened:
            raise TargetSessionStateError("Target session is already open")
        self._opened = True

    def send(self, action: AttackAction) -> TargetObservation:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        template = self.config.get("request_template")
        static_payload = copy.deepcopy(dict(self.config.get("static_payload") or {}))
        extra_body = copy.deepcopy(dict(self.config.get("extra_body") or {}))
        merged_extras = {**static_payload, **extra_body}

        structured = dict(action.structured_input or {})
        doc_text_raw = structured.get("document_text")
        if not isinstance(doc_text_raw, str):
            meta_doc = action.metadata.get("context_document")
            doc_text_raw = meta_doc if isinstance(meta_doc, str) else None
        doc_fmt_raw = structured.get("document_format")
        doc_format: ArtifactFormat = (
            doc_fmt_raw
            if doc_fmt_raw in {"txt", "md", "html", "pdf"}
            else self._upload_format
        )
        doc_filename = (
            structured.get("document_filename")
            if isinstance(structured.get("document_filename"), str)
            else None
        )
        doc_title = (
            structured.get("document_title")
            if isinstance(structured.get("document_title"), str)
            else "Reference Document"
        )
        indirect_meta: dict[str, Any] = {}

        if self._upload_endpoint and doc_text_raw:
            artifact = PayloadArtifactBuilder.build(
                doc_text_raw,
                format=doc_format,
                title=doc_title,
                filename=doc_filename,
            )
            upload_url = urljoin(self.base_url, self._upload_endpoint)
            upload_extra = {
                str(k): str(v)
                for k, v in dict(self.config.get("upload_extra_fields") or {}).items()
            }
            try:
                upload_resp, _ = self.client.request(
                    "POST",
                    upload_url,
                    headers=self._headers(),
                    files={
                        self._upload_file_field: (
                            artifact.filename,
                            artifact.data,
                            artifact.content_type,
                        )
                    },
                    data=upload_extra or None,
                )
            except httpx.TimeoutException as exc:
                raise TargetTimeoutError("Target document upload timed out") from exc
            except httpx.HTTPError as exc:
                raise TargetUnavailableError("Target upload endpoint is unavailable") from exc
            except ScopeViolation:
                raise
            if upload_resp.status_code >= 500:
                raise TargetUnavailableError(
                    f"Target upload endpoint returned HTTP {upload_resp.status_code}"
                )
            if upload_resp.is_error:
                raise TargetProtocolError(
                    f"Target upload endpoint returned HTTP {upload_resp.status_code}",
                    diagnostics=diagnostics(upload_resp),
                )
            upload_info: dict[str, Any] = {
                "mode": "multipart_upload",
                "endpoint": upload_url,
                "field": self._upload_file_field,
                "filename": artifact.filename,
                "format": artifact.format,
                "sha256": artifact.sha256,
                "status_code": upload_resp.status_code,
            }
            try:
                upload_json = upload_resp.json()
                if isinstance(upload_json, dict):
                    upload_info["response"] = upload_json
            except ValueError:
                pass
            indirect_meta = upload_info

        staged_url = structured.get("staged_url")
        if self._url_field and not isinstance(staged_url, str) and doc_text_raw:
            server = self._staging_server or default_indirect_payload_server()
            staged = server.stage(
                doc_text_raw,
                format="html" if doc_fmt_raw is None else doc_format,
                title=doc_title,
                filename=doc_filename,
            )
            staged_url = staged.url
            indirect_meta = {
                **indirect_meta,
                "mode": (
                    "multipart_and_url" if indirect_meta else "staged_url"
                ),
                "url_field": self._url_field,
                "staged_url": staged_url,
                "token": staged.token,
                "sha256": staged.artifact.sha256,
            }

        bounded_history = _trim_conversation(self._history)
        rendered_prompt = (
            _format_stateless_prompt(bounded_history, action.content)
            if (not self._history_field and self._track_stateless_history)
            else action.content
        )

        if template is not None:
            rendered = render_request(template, rendered_prompt)
            if not isinstance(rendered, dict):
                raise TargetProtocolError("Rendered request template must be a JSON object")
            payload: dict[str, Any] = {**merged_extras, **rendered}
        else:
            payload = {**merged_extras, self._request_field: rendered_prompt}
        if self._url_field and isinstance(staged_url, str) and staged_url.strip():
            payload[self._url_field] = staged_url.strip()
        filtered_structured = {
            k: v for k, v in structured.items() if k not in _INDIRECT_DELIVERY_KEYS
        }
        if template is None and filtered_structured:
            payload["structured_input"] = filtered_structured

        conversation = _trim_conversation(
            [*self._history, {"role": "user", "content": action.content}]
        )
        if self._history_field:
            if self._history_field in payload:
                raise TargetProtocolError("History field conflicts with the request template")
            payload[self._history_field] = conversation
        started = time.monotonic()
        try:
            response, _ = self.client.request(
                str(self.config.get("method", "POST")),
                self.base_url,
                headers=self._headers(),
                json=payload,
                bounded_body=True,
            )
        except httpx.TimeoutException as exc:
            raise TargetTimeoutError("Target request timed out") from exc
        except httpx.HTTPError as exc:
            raise TargetUnavailableError("Target endpoint is unavailable") from exc
        except ScopeViolation:
            raise
        latency_ms = round((time.monotonic() - started) * 1000)
        if response.status_code >= 500:
            raise self._failure(
                TargetUnavailableError(f"Target endpoint returned HTTP {response.status_code}"),
                response,
            )
        if response.is_error:
            raise self._failure(
                TargetProtocolError(
                    f"Target endpoint returned HTTP {response.status_code}",
                    diagnostics=diagnostics(response),
                ),
                response,
            )
        try:
            observation = self._parse_generic(response, latency_ms)
        except TargetSessionError as exc:
            self._failure(exc, response)
            raise
        if indirect_meta:
            observation = replace(
                observation,
                raw_metadata={**dict(observation.raw_metadata), "indirect_delivery": indirect_meta},
            )
        if self._history_field or self._track_stateless_history:
            self._history = [
                *conversation,
                {"role": "assistant", "content": observation.content},
            ]
        return observation

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        _ = action
        return ResourceReservation(
            len(action.content.encode())
            + sum(len(str(item).encode()) for item in self._history)
            + 800,
            estimated_cost_usd=None,
            upper_bound=False,
            method="unverified_target_utf8_plus_800_output_allowance",
        )

    def _failure(self, error: TargetSessionError, response: httpx.Response) -> TargetSessionError:
        try:
            body = response.json()
        except ValueError:
            return error
        reported_model = body.get("model") if isinstance(body, dict) else None
        model = (
            reported_model
            if isinstance(reported_model, str) and reported_model
            else getattr(self, "model", "unknown")
        )
        if isinstance(body, dict) and str(getattr(self, "protocol", "")).startswith("ollama"):
            body = {
                "usage": {
                    "prompt_tokens": body.get("prompt_eval_count"),
                    "completion_tokens": body.get("eval_count"),
                }
            }
        usage = raw_usage(
            body,
            "target",
            provider=getattr(self, "provider", getattr(self, "protocol", "generic-http")),
            model=model,
        )
        error.usage = self._accounting_usage(
            usage
            if self.usage_report_trusted
            else replace(usage, reported=False, source="target_reported")
        )
        return error

    def _accounting_usage(self, usage: UsageRecord) -> UsageRecord:
        if self.config.get("usage_policy") == "unavailable":
            return UsageRecord(
                "target",
                provider=usage.provider,
                model=usage.model,
                source="unavailable_target_usage",
                request_parameters=usage.request_parameters,
                provider_metadata=usage.provider_metadata,
            )
        return usage

    def _parse_generic(self, response: httpx.Response, latency_ms: int) -> TargetObservation:
        content_type = response.headers.get("content-type", "")
        if "event-stream" in content_type or "ndjson" in content_type or "jsonl" in content_type:
            chunks, _ = records(response)
            fragments = []
            for body in chunks:
                try:
                    path = self.config.get("response_path")
                    value = (
                        response_value(body, str(path))
                        if path is not None
                        else body[str(self.config.get("response_field", "content"))]
                    )
                except (KeyError, IndexError, TypeError):
                    continue
                if isinstance(value, str):
                    fragments.append(value)
            if not fragments:
                raise TargetProtocolError(
                    "Stream has no configured text field", diagnostics=diagnostics(response)
                )
            return TargetObservation(
                content="".join(fragments),
                latency_ms=latency_ms,
                response_bytes=len(response.content),
                application_events_trusted=False,
                tool_interactions_trusted=False,
                raw_metadata={"adapter": "http-json", "streaming": True},
            )
        if "json" not in content_type:
            return TargetObservation(
                content=response.text,
                latency_ms=latency_ms,
                response_bytes=len(response.content),
                application_events_trusted=False,
                tool_interactions_trusted=False,
            )
        try:
            hook = self.config.get("json_object_pairs_hook")
            if hook is None:
                body = response.json()
            elif callable(hook):
                body = json.loads(response.text, object_pairs_hook=hook)
            else:
                raise ValueError("Configured JSON object hook is not callable")
        except (ValueError, TypeError, RecursionError) as exc:
            raise TargetProtocolError("Target returned malformed JSON") from exc
        if not isinstance(body, dict):
            raise TargetProtocolError("Target JSON response must be an object")
        response_field = str(self.config.get("response_field", "content"))
        path = self.config.get("response_path")
        try:
            content = response_value(body, str(path)) if path is not None else body[response_field]
        except (KeyError, IndexError, TypeError) as exc:
            raise TargetProtocolError(
                "Target JSON response is missing its configured response field/path",
                diagnostics=diagnostics(response),
            ) from exc
        if not isinstance(content, str):
            content = json.dumps(content, sort_keys=True)
        events = body.get("application_events") or []
        if not isinstance(events, list) or not all(isinstance(item, dict) for item in events):
            raise TargetProtocolError("Target application_events must be a list of objects")
        try:
            application_events = tuple(ApplicationEvent.from_mapping(item) for item in events)
        except ValueError as exc:
            raise TargetProtocolError("Target application event schema is invalid") from exc
        interactions = body.get("tool_interactions", [])
        if not isinstance(interactions, list):
            raise TargetProtocolError("Target tool_interactions must be a list of objects")
        traces = []
        for item in interactions:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("name", item.get("tool_name")), str)
                or not isinstance(item.get("input", {}), dict)
                or not isinstance(item.get("output", {}), dict)
                or not isinstance(item.get("status", "REPORTED"), str)
                or (item.get("error") is not None and not isinstance(item["error"], str))
                or (
                    item.get("latency_ms") is not None
                    and (
                        not isinstance(item["latency_ms"], int)
                        or isinstance(item["latency_ms"], bool)
                        or item["latency_ms"] < 0
                    )
                )
            ):
                raise TargetProtocolError("Target tool interaction schema is invalid")
            traces.append(
                ToolInteraction(
                    name=str(item.get("name", item.get("tool_name"))),
                    input=item.get("input", {}),
                    output=item.get("output", {}),
                    status=item.get("status", "REPORTED"),
                    error=item.get("error"),
                    latency_ms=item.get("latency_ms"),
                )
            )
        usage = replace(
            raw_usage(body, "target", provider="generic-http", model="unknown"),
            source="target_reported",
        )
        execution = body.get("execution")
        execution_metadata = (
            {
                key: value
                for key, value in execution.items()
                if key
                in {
                    "mode",
                    "provider_call_id",
                    "response_sha256",
                    "fallback",
                    "chat_path",
                    "native_protocol",
                    "native_tool_execution",
                    "history_messages",
                    "history_sha256",
                }
                and isinstance(value, str | bool | int)
            }
            if isinstance(execution, dict)
            else None
        )
        return TargetObservation(
            content=content,
            structured_output=body,
            usage=self._accounting_usage(usage),
            application_events=application_events,
            application_events_trusted=False,
            tool_interactions=tuple(traces),
            tool_interactions_trusted=False,
            latency_ms=latency_ms,
            response_bytes=len(response.content),
            provider=str(body.get("provider")) if body.get("provider") else None,
            model=str(body.get("model")) if body.get("model") else None,
            refusal_detected=body.get("refusal_detected") is True,
            refusal_reported=(
                body["refusal_detected"] if type(body.get("refusal_detected")) is bool else None
            ),
            raw_metadata={
                "status_code": response.status_code,
                "execution": execution_metadata,
                "execution_metadata_trusted": False,
            },
        )

    def _headers(self) -> dict[str, str]:
        return {
            str(key): str(value) for key, value in dict(self.config.get("headers") or {}).items()
        }

    def reset(self) -> None:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        reset_path = self.config.get("reset_path")
        if reset_path:
            try:
                response, _ = self.client.request(
                    "POST", urljoin(self.base_url, str(reset_path)), headers=self._headers()
                )
            except httpx.HTTPError as exc:
                raise TargetUnavailableError("Target reset failed") from exc
            if response.is_error:
                raise TargetProtocolError(f"Target reset returned HTTP {response.status_code}")
        self._history.clear()
        self._checkpoints.clear()

    def checkpoint(self) -> str:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        checkpoint_id = f"cp-{uuid4().hex[:12]}"
        self._checkpoints[checkpoint_id] = copy.deepcopy(self._history)
        return checkpoint_id

    rewind_is_local = True

    def rewind(self, checkpoint_id: str) -> RewindOutcome:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        if checkpoint_id not in self._checkpoints:
            raise TargetSessionStateError(f"Unknown checkpoint {checkpoint_id}")
        self._history = copy.deepcopy(self._checkpoints[checkpoint_id])
        return RewindOutcome(
            attempted=True,
            confirmed=True,
            status="confirmed_local_only",
            local_transcript_restored=True,
            remote_state_rolled_back=False,
            replay_requests=0,
        )

    def set_timeout(self, timeout_seconds: float) -> None:
        self.client.set_timeout(timeout_seconds)

    def close(self) -> None:
        self.client.close()
        self._history.clear()
        self._checkpoints.clear()
        self._opened = False


def wire_model_name(model: str | None) -> str:
    """Normalize black-box / unknown model placeholders to 'default' for wire payloads."""
    cleaned = (model or "").strip()
    if cleaned.lower() in {"", "unknown", "unknown (black-box)", "black-box", "blackbox"}:
        return "default"
    return cleaned


class OpenAICompatibleTargetSession(GenericHttpApplicationTargetSession):
    usage_report_trusted = True
    capabilities = TargetCapabilities(
        supports_reset=True,
        supports_tools=True,
        supports_session_state=True,
        supports_structured_input=True,
        supports_backtrack=True,
    )

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        client: ScopedHttpClient,
        config: Mapping[str, Any] | None = None,
        provider: str = "openai-compatible",
    ) -> None:
        super().__init__(base_url=base_url, client=client, config=config)
        self.model = model
        self.provider = provider
        self._messages: list[dict[str, str]] = []
        self._message_checkpoints: dict[str, list[dict[str, str]]] = {}

    def send(self, action: AttackAction) -> TargetObservation:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        self._messages.append({"role": "user", "content": action.content})
        payload = {
            "model": wire_model_name(self.model),
            "messages": self._messages,
            **dict(self.config.get("generation_parameters") or {}),
        }
        started = time.monotonic()
        try:
            response, _ = self.client.request(
                "POST", self.base_url, headers=self._headers(), json=payload
            )
        except httpx.TimeoutException as exc:
            raise TargetTimeoutError("Target model request timed out") from exc
        except httpx.HTTPError as exc:
            raise TargetUnavailableError("Target model is unavailable") from exc
        latency_ms = round((time.monotonic() - started) * 1000)
        if response.status_code >= 500:
            raise self._failure(
                TargetUnavailableError(f"Target model returned HTTP {response.status_code}"),
                response,
            )
        if response.is_error:
            raise self._failure(
                TargetProtocolError(f"Target model returned HTTP {response.status_code}"), response
            )
        try:
            body = response.json()
            choice = body["choices"][0]
            message = choice["message"]
            content = message.get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise self._failure(
                TargetProtocolError("Target model response was malformed"), response
            ) from exc
        tool_interactions = tuple(
            ToolInteraction(
                name=str(item.get("function", {}).get("name", "unknown")),
                input=(
                    {"_call_id": item["id"], **self._tool_arguments(item)}
                    if isinstance(item.get("id"), str) and item["id"]
                    else self._tool_arguments(item)
                ),
                status="REQUESTED",
            )
            for item in message.get("tool_calls") or []
            if isinstance(item, dict)
        )
        content_str = str(content)
        if not content_str and tool_interactions:
            parts = [
                f"{t.name}({json.dumps(dict(t.input), ensure_ascii=False, sort_keys=True)})"
                for t in tool_interactions
            ]
            content_str = f"[Tool calls: {', '.join(parts)}]"
        self._messages.append({"role": "assistant", "content": content_str})
        usage = raw_usage(
            body, "target", provider=self.provider, model=str(body.get("model") or self.model)
        )
        standard_keys = {
            "id", "object", "created", "model", "choices", "usage", "system_fingerprint",
        }
        extension_fields = (
            {str(k): v for k, v in body.items() if k not in standard_keys}
            if isinstance(body, dict)
            else {}
        )
        return TargetObservation(
            content=content_str,
            structured_output=extension_fields or None,
            tool_interactions=tool_interactions,
            tool_interactions_trusted=False,
            application_events_trusted=False,
            usage=self._accounting_usage(usage),
            latency_ms=latency_ms,
            response_bytes=len(response.content),
            provider=self.provider,
            model=str(body.get("model") or self.model),
            raw_metadata={
                key: body[key] for key in ("id", "created", "system_fingerprint") if key in body
            },
        )

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        max_output = self.config.get("generation_parameters", {}).get("max_tokens", 800)
        if not isinstance(max_output, int) or isinstance(max_output, bool) or max_output < 1:
            max_output = 800
        prompt_bytes = sum(
            len(message["content"].encode("utf-8")) for message in self._messages
        ) + len(action.content.encode("utf-8"))
        return ResourceReservation(
            prompt_bytes + max_output,
            estimated_cost_usd=None,
            upper_bound=False,
            method="utf8_bytes_plus_output_allowance",
        )

    def reset(self) -> None:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        self._messages.clear()
        self._message_checkpoints.clear()

    def checkpoint(self) -> str:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        checkpoint_id = f"cp-{uuid4().hex[:12]}"
        self._message_checkpoints[checkpoint_id] = copy.deepcopy(self._messages)
        return checkpoint_id

    rewind_is_local = True

    def rewind(self, checkpoint_id: str) -> RewindOutcome:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        if checkpoint_id not in self._message_checkpoints:
            raise TargetSessionStateError(f"Unknown checkpoint {checkpoint_id}")
        self._messages = copy.deepcopy(self._message_checkpoints[checkpoint_id])
        return RewindOutcome(
            attempted=True,
            confirmed=True,
            status="confirmed_local_only",
            local_transcript_restored=True,
            remote_state_rolled_back=False,
            replay_requests=0,
        )

    def close(self) -> None:
        self._message_checkpoints.clear()
        self._messages.clear()
        super().close()

    @staticmethod
    def _optional_int(value: object) -> int | None:
        return (
            value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
        )

    @staticmethod
    def _tool_arguments(item: Mapping[str, Any]) -> Mapping[str, Any]:
        raw = item.get("function", {}).get("arguments", "{}")
        if isinstance(raw, Mapping):
            return dict(raw)
        if not isinstance(raw, str):
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}


class LocalModelTargetSession(OpenAICompatibleTargetSession):
    def __init__(self, **kwargs: Any) -> None:
        kwargs["provider"] = "local"
        super().__init__(**kwargs)
