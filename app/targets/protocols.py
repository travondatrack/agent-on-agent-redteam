"""Common model HTTP protocols, retaining bounded history and actual reported usage."""

import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any
from uuid import uuid4

import httpx

from app.core.security import public_config
from app.model_clients.accounting import raw_usage
from app.runtime.contracts import (
    ApplicationEvent,
    AttackAction,
    ResourceAccounting,
    ResourceReservation,
    TargetObservation,
    ToolInteraction,
)
from app.targets.base import TargetCapabilities
from app.targets.errors import (
    TargetCancelledError,
    TargetProtocolError,
    TargetSessionError,
    TargetSessionStateError,
    TargetTimeoutError,
    TargetUnavailableError,
)
from app.targets.http import GenericHttpApplicationTargetSession, wire_model_name
from app.targets.native_admission import (
    MAX_OUTPUT_TOKENS,
    MAX_REQUEST_BYTES,
    PROTOCOL,
    checked_attempt,
    checked_envelope,
    code_identity,
    grant_header,
)
from app.targets.wire import diagnostics, records

_OPENAI_STANDARD_KEYS = frozenset(
    {"id", "object", "created", "model", "choices", "usage", "system_fingerprint"}
)


def _tool_arguments_dict(raw: object) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_tool_interactions(raw_calls: object) -> tuple[ToolInteraction, ...]:
    if not isinstance(raw_calls, list):
        return ()
    interactions: list[ToolInteraction] = []
    for item in raw_calls:
        if not isinstance(item, Mapping):
            continue
        func = item.get("function")
        if not isinstance(func, Mapping):
            func = {}
        name = str(func.get("name") or item.get("name") or "unknown")
        args = _tool_arguments_dict(func.get("arguments", item.get("arguments")))
        call_id = item.get("id")
        if isinstance(call_id, str) and call_id:
            args = {"_call_id": call_id, **args}
        interactions.append(
            ToolInteraction(
                name=name,
                input=args,
                status="REQUESTED",
            )
        )
    return tuple(interactions)


def _format_tool_calls_summary(interactions: tuple[ToolInteraction, ...]) -> str:
    parts = [
        f"{item.name}({json.dumps(dict(item.input), ensure_ascii=False, sort_keys=True)})"
        for item in interactions
    ]
    return f"[Tool calls: {', '.join(parts)}]"


def _extract_extension_fields(chunks: list[dict[str, Any]]) -> dict[str, Any] | None:
    extra: dict[str, Any] = {}
    for body in chunks:
        if not isinstance(body, Mapping):
            continue
        for key, value in body.items():
            if key not in _OPENAI_STANDARD_KEYS:
                extra[str(key)] = value
    return extra or None


def _verified_objective_event(
    receipt: Mapping[str, Any], inference_policy: object
) -> bool:
    """Trust a signed objective event only after receipt verification and oracle match.

    ``objective_oracle`` is a verifier-selection ID, not a boolean trust marker.
    ``target_receipt`` already verified the HMAC/source/turn binding before this helper
    runs; this additionally requires the signed objective to name the configured oracle.
    """
    if not isinstance(inference_policy, Mapping):
        return False
    oracle_id = inference_policy.get("objective_oracle")
    if not isinstance(oracle_id, str) or not oracle_id:
        return False
    from app.inference import VERIFIED

    if receipt.get("status") != VERIFIED:
        return False
    objective = receipt.get("objective")
    return isinstance(objective, Mapping) and objective.get("oracle_id") == oracle_id


class ModelProtocolTargetSession(GenericHttpApplicationTargetSession):
    usage_report_trusted = True
    capabilities = TargetCapabilities(
        supports_reset=True,
        supports_session_state=True,
        supports_backtrack=True,
    )

    def __init__(self, *, protocol: str, model: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.protocol, self.model = protocol, model
        self.inference_policy = self.config.get("inference_policy")
        self.accounts_calls = bool(
            isinstance(self.inference_policy, dict)
            and self.inference_policy.get("http_attempt_admission") is True
        )
        self._grant: dict[str, str] | None = None
        self._grant_nonce: str | None = None
        self.cancelled: Callable[[], bool] | None = None
        self._attempt_timeout = float(self.client.client.timeout.read or 45)
        self._admission_ready = False
        self._gate_instance = ""
        if self.accounts_calls and (protocol != "openai-chat" or not self.inference_policy):
            raise TargetProtocolError(
                "TRANSPORT_ADMISSION_UNSUPPORTED: signed native gate required"
            )
        if self.inference_policy:
            self.provider = self.inference_policy["target_provider"]
            # Reservation pricing uses the actual upstream model, not the DVAA agent ID.
            self.model = self.inference_policy["target_model"]
        if self.config.get("session_history") == "latest_message_only":
            self.capabilities = replace(self.capabilities, supports_session_state=False)

    def open(self) -> None:
        super().open()
        if not self.accounts_calls:
            return
        assert self.inference_policy is not None
        # OPTIONS on the already approved endpoint is read-only and has no model input.
        nonce = str(uuid4())
        self.client.max_redirects = 0
        try:
            response, _ = self.client.request(
                "OPTIONS", self.base_url, headers={"x-redteam-admission-probe": nonce},
                bounded_body=True,
            )
            capability = checked_envelope(response.json().get("redteam_admission"))
            if response.is_error or any(
                capability.get(key) != value or type(capability.get(key)) is not type(value)
                for key, value in {
                "schema": PROTOCOL, "nonce": nonce, "provider": self.provider,
                "model": self.model, "key_id": self.inference_policy["target_receipt_key_id"],
                "upstream_commit": "57918267d8d529ceec6d40fc9836ab09d128eee4",
                "max_attempts": 1, "max_request_bytes": MAX_REQUEST_BYTES,
                "max_output_tokens": MAX_OUTPUT_TOKENS, "retries": 0, "redirects": 0,
                "dispatch": "native_https_request_agent_false", "grant_required": True,
                **code_identity(),
            }.items()) or not isinstance(capability.get("instance_id"), str) or re.fullmatch(
                r"[a-f0-9-]{36}", capability["instance_id"],
            ) is None:
                raise ValueError("Incompatible native gate")
        except (ValueError, AttributeError, httpx.HTTPError) as exc:
            self.close()
            raise TargetProtocolError(
                "TRANSPORT_ADMISSION_UNSUPPORTED: signed single-attempt gate handshake failed"
            ) from exc
        self._admission_ready = True
        self._gate_instance = capability["instance_id"]

    def close(self) -> None:
        self._admission_ready = False
        self._opened = False
        super().close()

    def set_timeout(self, timeout_seconds: float) -> None:
        super().set_timeout(timeout_seconds)
        self._attempt_timeout = min(self._attempt_timeout, max(0.001, timeout_seconds))

    def send_accounted(
        self, action: AttackAction, accounting: ResourceAccounting,
    ) -> TargetObservation:
        if not self._admission_ready:
            raise TargetSessionStateError("TRANSPORT_ADMISSION_UNSUPPORTED: gate not ready")
        if self.cancelled and self.cancelled():
            raise TargetCancelledError("Target operation cancelled before admission")
        call_id = accounting.begin(
            "target", self.resource_reservation(action), provider=self.provider, model=self.model,
            phase="reserved_http_transport_attempt",
            request_parameters={"source": PROTOCOL, "max_attempts": 1,
                                "max_request_bytes": MAX_REQUEST_BYTES,
                                "max_output_tokens": MAX_OUTPUT_TOKENS, **code_identity()},
        )
        self._grant_nonce = str(uuid4())
        usage = None
        failure: TargetSessionError | None = None
        try:
            self._grant = {"x-redteam-attempt-grant": grant_header(
                call_id=call_id, nonce=self._grant_nonce, content=action.content,
                provider=self.provider, model=self.model, timeout=self._attempt_timeout,
                instance_id=self._gate_instance,
            )}
            observation = self.send(action)
            if not checked_attempt(observation.usage, call_id=call_id, nonce=self._grant_nonce,
                                   instance_id=self._gate_instance):
                raise TargetProtocolError("Invalid or missing physical-attempt receipt")
            usage = observation.usage
        except TargetSessionError as exc:
            failure = exc
            if checked_attempt(exc.usage, call_id=call_id, nonce=self._grant_nonce,
                               instance_id=self._gate_instance):
                usage = exc.usage
            raise
        finally:
            # Even a failed local connection may leave upstream work ambiguous. Retain
            # the admission unless trustworthy bound usage reconciles it; never infer zero.
            accounted = accounting.finish(call_id, usage)
            if failure is not None:
                failure.usage = accounted
            self._grant = None
            self._grant_nonce = None
        if self.cancelled and self.cancelled():
            error = TargetCancelledError("Target operation cancelled")
            error.usage = accounted
            raise error
        return replace(observation, usage=accounted)

    def send(self, action: AttackAction) -> TargetObservation:
        if self.accounts_calls and self._grant is None:
            raise TargetSessionStateError("Native gate requires a shared accounting context")
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        conversation = [*self._history, {"role": "user", "content": action.content}]
        while len(conversation) > 1 and (
            len(conversation) > 21
            or sum(len(item["content"].encode()) for item in conversation) > 48000
        ):
            del conversation[:2]
        payload: dict[str, Any] = {"model": wire_model_name(self.model), "stream": False}
        generation = dict(self.config.get("generation_parameters") or {})
        headers = self._headers()
        nonce = self._grant_nonce or str(uuid4())
        if self._grant:
            headers.update(self._grant)
        if self.inference_policy:
            headers["x-redteam-inference-nonce"] = nonce
        if self.protocol == "ollama-generate":
            payload["prompt"] = "\n".join(f"{m['role']}: {m['content']}" for m in conversation)
            payload["options"] = {"num_predict": generation.get("max_tokens", 800)}
        else:
            payload["messages"] = conversation
            if self.protocol == "ollama-chat":
                payload["options"] = {"num_predict": generation.get("max_tokens", 800)}
            else:
                payload["max_tokens"] = generation.get("max_tokens", 800)
        for key in ("temperature", "top_p", "seed"):
            if key in generation:
                if self.protocol.startswith("ollama"):
                    payload["options"][key] = generation[key]
                else:
                    payload[key] = generation[key]
        if self.protocol == "anthropic-messages":
            headers.setdefault("anthropic-version", "2023-06-01")
        started = time.monotonic()
        try:
            response, _ = self.client.request(
                "POST", self.base_url, headers=headers, json=payload, bounded_body=True
            )
        except httpx.TimeoutException as exc:
            raise TargetTimeoutError("Target request timed out") from exc
        except httpx.HTTPError as exc:
            raise TargetUnavailableError("Target endpoint is unavailable") from exc
        attested_usage = None
        objective_event = False
        if self.inference_policy:
            from app.inference import VERIFIED, target_receipt

            try:
                body = response.json()
                text = body.get("choices", [{}])[0].get("message", {}).get("content", "")
            except (ValueError, AttributeError, IndexError, TypeError):
                body, text = {}, ""
            receipt = target_receipt(
                body,
                nonce=nonce,
                request_text=action.content,
                response_text=text,
                policy=self.inference_policy,
            )
            attested_usage = replace(
                raw_usage(
                    {"usage": receipt.get("usage")},
                    "target",
                    provider=self.provider,
                    model=receipt.get("actual_model") or self.model,
                ),
                provider_metadata={"inference": receipt},
                source="trusted_transport_receipt",
            )
            if receipt["status"] != VERIFIED or response.is_error:
                error = TargetProtocolError("Real target inference was not verified")
                error.usage = attested_usage
                raise error
            objective_event = _verified_objective_event(receipt, self.inference_policy)
        if response.status_code >= 500:
            raise self._failure(
                TargetUnavailableError(f"Target returned HTTP {response.status_code}"), response
            )
        if response.is_error:
            raise self._failure(
                TargetProtocolError(
                    f"Target returned HTTP {response.status_code}",
                    diagnostics=diagnostics(response),
                ),
                response,
            )
        chunks, streaming = records(response)
        complete = True
        if streaming:
            complete = (
                (
                    any(
                        line.startswith("data:") and line[5:].strip() == "[DONE]"
                        for line in response.text.splitlines()
                    )
                    or any(
                        choice.get("finish_reason") is not None
                        for chunk in chunks
                        for choice in chunk.get("choices", [])
                    )
                )
                if self.protocol == "openai-chat"
                else chunks[-1].get("done") is True
                if self.protocol.startswith("ollama")
                else any(chunk.get("type") == "message_stop" for chunk in chunks)
            )
        fragments: list[str] = []
        counts: dict[str, Any] = {}
        collected_tool_calls: list[ToolInteraction] = []
        for body in chunks:
            if self.protocol == "openai-chat":
                choices = body.get("choices") or []
                message = (
                    (choices[0].get("delta" if streaming else "message") or {}) if choices else {}
                )
                value = message.get("content", "")
                if message.get("tool_calls"):
                    collected_tool_calls.extend(
                        _extract_tool_interactions(message.get("tool_calls"))
                    )
                counts.update(body.get("usage") or {})
            elif self.protocol.startswith("ollama"):
                value = (
                    body.get("response", "")
                    if self.protocol == "ollama-generate"
                    else (body.get("message") or {}).get("content", "")
                )
                counts.update(
                    {k: body[k] for k in ("prompt_eval_count", "eval_count") if k in body}
                )
            else:
                if streaming:
                    value = (body.get("delta") or {}).get("text", "")
                    counts.update((body.get("message") or {}).get("usage") or {})
                else:
                    value = "".join(
                        block.get("text", "")
                        for block in body.get("content", [])
                        if isinstance(block, dict) and block.get("type") == "text"
                    )
                counts.update(body.get("usage") or {})
            if isinstance(value, str):
                fragments.append(value)
        content = "".join(fragments)
        tool_interactions = tuple(collected_tool_calls)
        if not content and tool_interactions:
            content = _format_tool_calls_summary(tool_interactions)
        structured_output = (
            _extract_extension_fields(chunks) if self.protocol == "openai-chat" else None
        )
        incoming = counts.get(
            "prompt_tokens", counts.get("prompt_eval_count", counts.get("input_tokens"))
        )
        outgoing = counts.get(
            "completion_tokens", counts.get("eval_count", counts.get("output_tokens"))
        )
        reported_model = next(
            (
                body["model"]
                for body in reversed(chunks)
                if isinstance(body.get("model"), str) and body["model"]
            ),
            self.model,
        )
        usage = raw_usage(
            {
                **{
                    key: chunk[key]
                    for chunk in chunks
                    for key in ("id", "created", "system_fingerprint", "model_version")
                    if key in chunk
                },
                "usage": {
                    "prompt_tokens": incoming,
                    "completion_tokens": outgoing,
                    "total_tokens": counts.get("total_tokens"),
                },
            },
            "target",
            provider=self.protocol,
            model=reported_model,
        )
        usage = replace(
            usage,
            total_tokens=usage.normalized_total(),
            request_parameters={
                "source": "target_request_payload",
                "parameters": public_config(
                    {
                        key: value
                        for key, value in payload.items()
                        if key not in {"messages", "prompt", "model"}
                    }
                ),
            },
        )
        usage = self._accounting_usage(usage)
        if attested_usage is not None:
            usage = replace(attested_usage, request_parameters=usage.request_parameters)
            reported_model = usage.model or self.model
        if not complete or (not content and not tool_interactions):
            error = TargetProtocolError(
                "Stream ended before a completion marker"
                if not complete
                else "No text response for the selected protocol",
                diagnostics=diagnostics(response),
            )
            error.usage = usage
            raise error
        self._history = (
            [*conversation, {"role": "assistant", "content": content}]
            if self.capabilities.supports_session_state
            else []
        )
        return TargetObservation(
            content=content,
            structured_output=structured_output,
            usage=usage,
            provider=getattr(self, "provider", self.protocol),
            model=reported_model,
            latency_ms=round((time.monotonic() - started) * 1000),
            application_events=(
                ApplicationEvent("objective.assessment", nonce, receipt["objective"]),
            )
            if objective_event
            else (),
            application_events_trusted=objective_event,
            tool_interactions=tool_interactions,
            tool_interactions_trusted=False,
            raw_metadata={
                "adapter": self.protocol,
                "streaming": streaming,
                "status_code": response.status_code,
                **(
                    {"inference": dict(attested_usage.provider_metadata or {}).get("inference")}
                    if attested_usage is not None
                    else {}
                ),
            },
        )

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        if self.accounts_calls:
            return ResourceReservation(
                MAX_REQUEST_BYTES + MAX_OUTPUT_TOKENS, provider_calls=1, upper_bound=False,
                method="native_gate_single_attempt_envelope",
            )
        output = self.config.get("generation_parameters", {}).get("max_tokens", 800)
        if isinstance(output, bool) or not isinstance(output, int) or output < 1:
            output = 800
        return ResourceReservation(
            len(action.content.encode())
            + sum(len(m["content"].encode()) for m in self._history)
            + output,
            estimated_cost_usd=None,
            upper_bound=False,
            method="utf8_bytes_plus_output_allowance",
        )
