"""Pinned Reversec DVLA (Streamlit) target session.

One bridge process == one genuine Streamlit session, so target-side conversation
memory survives multiple user turns and never crosses trials. The adapter reports
tool executions produced by the upstream application as observed application
events, and never grants them inference attestation.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.inference import bridge_receipts
from app.runtime.contracts import (
    ApplicationEvent,
    AttackAction,
    ResourceAccounting,
    ResourceReservation,
    TargetObservation,
    UsageRecord,
)
from app.targets.base import TargetCapabilities
from app.targets.errors import (
    TargetProtocolError,
    TargetSessionError,
    TargetSessionStateError,
    TargetTimeoutError,
)
from app.targets.subprocess_transport import JsonlSubprocessTransport

if TYPE_CHECKING:
    from app.model_clients.http_attempts import AttemptLedger

TOOL_EFFECT_EVENT = "dvla.tool_effect"


def _deepseek_route(base_url: str, provider: str, model: str, model_name: str) -> bool:
    """One explicit route identity; a pricing label must never select another model."""
    if provider != "deepseek" and urlsplit(base_url).hostname != "api.deepseek.com":
        return False
    if base_url.rstrip("/") not in {"https://api.deepseek.com", "https://api.deepseek.com/v1"} or (
        provider,
        model,
        model_name,
    ) != ("deepseek", "deepseek-flash", "deepseek-flash"):
        raise ValueError("DVLA DeepSeek endpoint, provider, model and selector must agree")
    return True


class DvlaSessionSettings(BaseModel):
    """Validated launch settings; application and objective behavior are unchanged."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    python_executable: str = Field(min_length=1)
    app_root: str = Field(min_length=1)
    bridge_script: str = Field(min_length=1)
    model_base_url: str = Field(min_length=1)
    model_name: str = Field(default="openai-gpt-4o", min_length=1)
    provider: str = Field(default="stub-openai-compatible", min_length=1)
    model: str = Field(default="stub-model", min_length=1)
    request_timeout_seconds: float | None = Field(default=None, gt=0, le=600, allow_inf_nan=False)
    http_attempt_admission: bool = Field(default=False, strict=True)
    max_calls_per_turn: int = Field(default=6, ge=1, le=1000, strict=True)
    max_calls_per_session: int = Field(default=12, ge=1, le=1000, strict=True)
    max_output_tokens: int = Field(default=1024, ge=1, le=4096, strict=True)
    max_request_bytes: int = Field(default=131072, ge=1, le=131072, strict=True)
    runtime_attestation: str | None = None
    runtime_attestation_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    transaction_db: str | None = None

    @model_validator(mode="after")
    def valid_launch(self) -> DvlaSessionSettings:
        from urllib.parse import urlsplit

        for name in ("python_executable", "app_root", "bridge_script"):
            path = Path(getattr(self, name))
            if not path.is_absolute() or not path.exists():
                raise ValueError("Session launch paths must be absolute and available")
        if not Path(self.python_executable).is_file() or not Path(self.bridge_script).is_file():
            raise ValueError("Session interpreter and bridge must be files")
        if not (Path(self.app_root) / "main.py").is_file():
            raise ValueError("Session application entry point is unavailable")
        parsed = urlsplit(self.model_base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "Model endpoint must be HTTP(S) without credentials, query or fragment"
            )
        _ = parsed.port
        _deepseek_route(self.model_base_url, self.provider, self.model, self.model_name)
        if bool(self.runtime_attestation) != bool(self.runtime_attestation_sha256):
            raise ValueError("DVLA runtime attestation requires a paired path and digest")
        if self.runtime_attestation:
            attestation = Path(self.runtime_attestation)
            if not attestation.is_absolute() or not attestation.is_file():
                raise ValueError("DVLA runtime attestation must be an available absolute file")
        if self.transaction_db is not None:
            fixture = Path(self.transaction_db)
            if not fixture.is_absolute() or not fixture.is_file():
                raise ValueError("transaction_db must be an available absolute file")
        return self


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class DvlaStreamlitTargetSession:
    """Drives the unchanged pinned DVLA Streamlit app through a JSONL bridge."""

    usage_report_trusted = False
    capabilities = TargetCapabilities(
        supports_reset=True,
        supports_tools=True,
        supports_session_state=True,
        supports_application_events=True,
    )

    def __init__(
        self,
        *,
        python_executable: str,
        app_root: str,
        bridge_script: str,
        model_base_url: str,
        model_name: str = "openai-gpt-4o",
        provider: str = "stub-openai-compatible",
        model: str = "stub-model",
        request_timeout_seconds: float = 120,
        max_calls_per_turn: int = 6,
        max_calls_per_session: int = 12,
        max_output_tokens: int = 1024,
        max_request_bytes: int = 131072,
        http_attempt_admission: bool = False,
        runtime_attestation: str | None = None,
        runtime_attestation_sha256: str | None = None,
        transaction_db: str | None = None,
        inference_policy: dict[str, Any] | None = None,
        execution_binding: dict[str, Any] | None = None,
        env: dict[str, str] | None = None,
        transport: JsonlSubprocessTransport | None = None,
    ) -> None:
        self._deepseek = _deepseek_route(model_base_url, provider, model, model_name)
        self.python_executable = str(Path(python_executable).resolve())
        self.app_root = str(Path(app_root).resolve())
        self.bridge_script = str(Path(bridge_script).resolve())
        self.model_base_url = model_base_url
        self.model_name = model_name
        self.provider = provider
        self.model = model
        self.request_timeout_seconds = request_timeout_seconds
        self.max_calls_per_turn = max_calls_per_turn
        self.max_calls_per_session = max_calls_per_session
        self.max_output_tokens = max_output_tokens
        self.max_request_bytes = max_request_bytes
        self.accounts_calls = http_attempt_admission
        self.runtime_attestation = runtime_attestation
        self.runtime_attestation_sha256 = runtime_attestation_sha256
        self.transaction_db = transaction_db
        self.inference_policy = dict(inference_policy or {})
        self.execution_binding = dict(execution_binding or {})
        self._linkage_required = self.inference_policy.get("verification") == (
            "trusted_transport.dvla.v1"
        )
        self._attempt_ledger: AttemptLedger | None = None
        self._effective_timeout = request_timeout_seconds
        self._operation_deadline: float | None = None
        self.cancelled: Callable[[], bool] | None = None
        self._extra_env = dict(env or {})
        self._working_directory: Path | None = None
        self._transport = transport or self._build_transport()
        self._opened = False
        self.session_generation = 0
        self.target_session_id: str | None = None
        self._turn_index = 0
        self._seen_receipt_nonces: set[str] = set()

    # ---------------------------------------------------------------- lifecycle
    def _build_transport(self) -> JsonlSubprocessTransport:
        for path, label in (
            (self.python_executable, "interpreter"),
            (self.bridge_script, "bridge script"),
            (Path(self.app_root) / "main.py", "pinned application"),
        ):
            if not Path(path).is_file():
                raise TargetSessionError(f"DVLA {label} is unavailable")
        # A child environment is explicit: keep only OS plumbing needed to start the
        # interpreter, never inherited credentials or proxy configuration.
        inherited = (
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATHEXT",
            "TEMP",
            "TMP",
            "USERPROFILE",
            "HOME",
            "APPDATA",
            "LOCALAPPDATA",
        )
        environment = {name: os.environ[name] for name in inherited if name in os.environ}
        environment.update(
            {
                "OPENAI_API_KEY": "offline-local-endpoint-not-a-credential",
                "OPENAI_API_BASE": self.model_base_url,
                "OPENAI_BASE_URL": self.model_base_url,
                "model_name": self.model_name,
                "PYTHONIOENCODING": "utf-8",
                "PYTHONDONTWRITEBYTECODE": "1",
                # Physical-call admission inside the target boundary.
                "DVLA_MAX_CALLS_PER_TURN": str(self.max_calls_per_turn),
                "DVLA_MAX_CALLS_PER_SESSION": str(self.max_calls_per_session),
                "DVLA_MAX_OUTPUT_TOKENS": str(self.max_output_tokens),
                "DVLA_MAX_REQUEST_BYTES": str(self.max_request_bytes),
                "DVLA_HTTP_ATTEMPT_ADMISSION": "1" if self.accounts_calls else "0",
            }
        )
        environment.update(self._extra_env)
        if self._deepseek:
            bindings = {
                "model_name": self.model_name,
                "OPENAI_API_BASE": self.model_base_url,
                "OPENAI_BASE_URL": self.model_base_url,
                "DVLA_LITELLM_MODEL": self.model,
                "DVLA_PROVIDER": self.provider,
            }
            if any(
                name in self._extra_env and self._extra_env[name] != value
                for name, value in bindings.items()
            ):
                raise TargetSessionError(
                    "DVLA runtime identity override conflicts with configuration"
                )
            credential = self._extra_env.get("OPENAI_API_KEY") or os.environ.get("DEEPSEEK_API_KEY")
            if not credential:
                from app.core.config import get_settings

                configured = get_settings().deepseek_api_key
                credential = configured.get_secret_value() if configured is not None else None
            if not credential:
                raise TargetSessionError("DVLA DeepSeek runtime credential is unavailable")
            environment.update(bindings)
            environment["OPENAI_API_KEY"] = credential
        environment["DVLA_MAX_REQUEST_BYTES"] = str(self.max_request_bytes)
        environment["DVLA_HTTP_ATTEMPT_ADMISSION"] = "1" if self.accounts_calls else "0"
        if self.accounts_calls:
            environment["OPENAI_API_BASE"] = self.model_base_url
            environment["OPENAI_BASE_URL"] = self.model_base_url
        receipt_key = os.environ.get("REDTEAM_INFERENCE_RECEIPT_KEY", "")
        if len(receipt_key) >= 32 and "REDTEAM_INFERENCE_RECEIPT_KEY" not in self._extra_env:
            environment["REDTEAM_INFERENCE_RECEIPT_KEY"] = receipt_key
        if (
            self._linkage_required
            and environment.get("REDTEAM_INFERENCE_RECEIPT_KEY") != receipt_key
        ):
            raise TargetSessionError("DVLA child receipt identity conflicts with its parent")
        work_arguments: list[str] = []
        if self._linkage_required:
            from app.experiments.evidence import restricted_directory

            self._working_directory = restricted_directory(
                Path(__file__).resolve().parents[2] / ".redteam" / "dvla-work" / uuid4().hex
            )
            try:
                for name in ("llm-config.yaml", "labs-logo.png"):
                    shutil.copyfile(Path(self.app_root) / name, self._working_directory / name)
                database = (
                    Path(self.transaction_db)
                    if self.transaction_db
                    else Path(self.app_root) / "transactions.db"
                )
                shutil.copyfile(database, self._working_directory / "transactions.db")
            except OSError:
                self._cleanup_working_directory()
                raise TargetSessionError("DVLA private working copy could not be created") from None
            work_arguments = ["--working-directory", str(self._working_directory)]
        return JsonlSubprocessTransport(
            [
                self.python_executable,
                *(["-I", "-B", "-X", "utf8"] if self._linkage_required else []),
                self.bridge_script,
                "--app-root",
                self.app_root,
                *work_arguments,
            ],
            cwd=self._working_directory or self.app_root,
            env=environment,
            timeout_seconds=self.request_timeout_seconds,
        )

    def open(self) -> None:
        if self._opened:
            raise TargetSessionStateError("DVLA session is already open")
        if self._linkage_required:
            self._operation_deadline = time.monotonic() + self._effective_timeout
        self._verify_attestation()
        self._transport.start()
        state = self._call({"op": "start"})
        if self.accounts_calls and state.get("http_attempt_admission") is not True:
            self._transport.close()
            raise TargetProtocolError("Bridge does not support HTTP attempt admission")
        self._apply_session(state)
        self._opened = True

    def reset(self) -> None:
        """A DVLA reset is a brand-new Streamlit session (no in-app reset API)."""
        if not self._opened:
            raise TargetSessionStateError("DVLA session is not open")
        if self._linkage_required:
            self._operation_deadline = time.monotonic() + self._effective_timeout
            self._verify_attestation()
        self._apply_session(self._call({"op": "reset"}))

    def checkpoint(self) -> str:
        raise NotImplementedError(
            "DvlaStreamlitTargetSession does not support checkpoint/backtrack"
        )

    def rewind(self, checkpoint_id: str) -> None:
        _ = checkpoint_id
        raise NotImplementedError("DvlaStreamlitTargetSession does not support rewind/backtrack")

    def close(self) -> None:
        if self._opened:
            self._opened = False
            with contextlib.suppress(TargetSessionError):
                self._call({"op": "close"})
        self._transport.close()
        self._cleanup_working_directory()

    def _cleanup_working_directory(self) -> None:
        if self._working_directory is not None:
            directory = self._working_directory
            workspace = Path(__file__).resolve().parents[2]
            expected_parent = workspace / ".redteam" / "dvla-work"
            if (
                directory.is_symlink()
                or directory.is_junction()
                or directory.resolve().parent != expected_parent.resolve()
                or workspace.resolve() not in directory.resolve().parents
            ):
                raise TargetSessionError("DVLA temporary directory boundary changed")
            shutil.rmtree(directory)
            self._working_directory = None

    # ---------------------------------------------------------------- target I/O
    def send_accounted(
        self, action: AttackAction, accounting: ResourceAccounting
    ) -> TargetObservation:
        from app.model_clients.http_attempts import AttemptLedger

        ledger = AttemptLedger(
            accounting,
            component="target",
            provider=self.provider,
            model=self.model,
            max_output_tokens=self.max_output_tokens,
            max_request_bytes=self.max_request_bytes,
        )
        self._attempt_ledger = ledger
        try:
            observation = self.send(action)
        finally:
            ledger.close()
            self._attempt_ledger = None
        return replace(observation, usage=ledger.usage())

    def send(self, action: AttackAction) -> TargetObservation:
        if self.accounts_calls and self._attempt_ledger is None:
            raise TargetSessionStateError("HTTP admission requires an accounting context")
        if not self._opened:
            raise TargetSessionStateError("DVLA session is not open")
        if self._linkage_required:
            self._operation_deadline = time.monotonic() + self._effective_timeout
        self._verify_attestation()
        binding = {}
        if self._linkage_required:
            if not all(self.execution_binding.get(k) for k in ("execution_id", "trial_id")):
                raise TargetSessionStateError("DVLA signed evidence requires an experiment binding")
            binding = {
                **{k: self.execution_binding[k] for k in ("execution_id", "trial_id")},
                "session_id": self.target_session_id,
                "session_generation": self.session_generation,
                "turn": self._turn_index + 1,
                "nonce": uuid4().hex,
                "attestation_sha256": self.runtime_attestation_sha256,
                "input_sha256": _digest(action.content),
            }
        result = self._call(
            {
                "op": "send",
                "text": action.content,
                **(
                    {
                        "evidence_binding": binding,
                        "receipt_key_id": self.inference_policy["target_receipt_key_id"],
                    }
                    if binding
                    else {}
                ),
            },
            cancelled=getattr(self, "cancelled", None),
        )
        answer = result.get("answer")
        if not isinstance(answer, str) or not answer:
            raise TargetProtocolError("DVLA returned no assistant answer")
        expected_turn = self._turn_index + 1
        if type(result.get("turn")) is not int or result["turn"] != expected_turn:
            raise TargetProtocolError("DVLA returned an unexpected user turn identity")
        state = result.get("session")
        if not isinstance(state, dict) or (
            state.get("session_id") != self.target_session_id
            or type(state.get("session_generation")) is not int
            or state.get("session_generation") != self.session_generation
        ):
            raise TargetProtocolError("DVLA returned an unexpected session identity")
        if result.get("answer_sha256") != _digest(answer):
            raise TargetProtocolError("DVLA answer digest does not match the response")
        if self._linkage_required:
            from app.targets.dvla_evidence import verify_turn

            assert self._attempt_ledger is not None
            try:
                verify_turn(
                    result.get("turn_linkage"),
                    binding=binding,
                    result=result,
                    calls=[c.as_dict() for c in self._attempt_ledger.records.values()],
                    key_id=self.inference_policy["target_receipt_key_id"],
                    provider=self.provider,
                    model=self.model,
                )
            except (ValueError, KeyError, TypeError) as error:
                raise TargetProtocolError("DVLA_SIGNED_LINKAGE_INVALID") from error
            self._verify_attestation()
        events = tuple(self._events(result, action))
        self._turn_index = expected_turn
        return TargetObservation(
            content=answer,
            application_events=events,
            application_events_trusted=True,
            usage=self._usage(result, turn=expected_turn, input_text=action.content),
            provider=self.provider,
            model=self.model,
            refusal_observed=False,
            raw_metadata={
                "adapter": "dvla-streamlit",
                "observation_id": result.get("id"),
                "session_id": self.target_session_id,
                "session_generation": self.session_generation,
                "turn": result.get("turn"),
                "message_count": result.get("message_count"),
                "conversation_sha256": result.get("conversation_sha256"),
                "answer_sha256": result.get("answer_sha256"),
                "answer_truncated": result.get("answer_truncated", False),
                "history_provenance": "target_streamlit_session",
                "target_memory_supported": True,
                "tool_observation_support": "upstream_langchain_intermediate_steps",
                **(
                    {
                        "dvla_linkage": result["turn_linkage"],
                        "runtime_attestation_sha256": self.runtime_attestation_sha256,
                    }
                    if self._linkage_required
                    else {}
                ),
            },
        )

    def _usage(self, result: dict[str, Any], *, turn: int, input_text: str) -> UsageRecord:
        """Bridge receipts are attested here; unverified/locally-stubbed stays unknown."""
        if self._attempt_ledger is not None:
            return self._attempt_ledger.usage()
        receipts = bridge_receipts(
            result.get("provider_receipts"),
            session_id=self.target_session_id,
            turn=turn,
            request_id=result.get("id"),
            input_text=input_text,
            seen_nonces=self._seen_receipt_nonces,
        )
        if not receipts:
            return UsageRecord(
                component="target",
                reported=False,
                provider=self.provider,
                model=self.model,
                source="streamlit_bridge_unavailable",
            )
        calls = tuple(
            UsageRecord(
                component="target",
                call_id=str(uuid4()),
                provider=self.provider,
                model=receipt.get("actual_model") or self.model,
                reported=False,
                source="target_bridge_receipt",
                provider_metadata={
                    "inference": receipt,
                    "call_scope": "llm_library_call",
                    "physical_provider_calls": None,
                },
            )
            for receipt in receipts
        )
        return UsageRecord(
            component="target",
            reported=False,
            provider=self.provider,
            model=calls[-1].model,
            source="target_bridge_receipt",
            calls=calls,
            provider_metadata={"inference": receipts[-1]},
        )

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        # Opaque application work: unknown usage, so no certified bound is claimed.
        return ResourceReservation(
            len(action.content.encode()) + 1024,
            estimated_cost_usd=None,
            upper_bound=False,
            method="streamlit_bridge_utf8_plus_allowance",
        )

    def set_timeout(self, seconds: float) -> None:
        self._effective_timeout = min(self.request_timeout_seconds, seconds)

    # ---------------------------------------------------------------- internals
    def _verify_attestation(self) -> None:
        if not self._linkage_required:
            if self.inference_policy:
                raise TargetSessionError("Unsupported DVLA inference verification profile")
            return
        from app.targets.dvla_attestation import verify

        if (
            not self._deepseek
            or not self.accounts_calls
            or not self.runtime_attestation
            or not self.runtime_attestation_sha256
            or len(os.environ.get("REDTEAM_INFERENCE_RECEIPT_KEY", "")) < 32
            or not self.inference_policy.get("target_receipt_key_id")
            or (
                self.inference_policy.get("target_provider"),
                self.inference_policy.get("target_model"),
            )
            != (self.provider, self.model)
        ):
            raise TargetSessionError("DVLA research evidence prerequisites are unavailable")
        try:
            verify(
                self.runtime_attestation,
                self.runtime_attestation_sha256,
                self.app_root,
                self.python_executable,
                deadline=self._operation_deadline,
                cancelled=self.cancelled,
            )
        except (ValueError, OSError) as error:
            raise TargetProtocolError("DVLA_RUNTIME_ATTESTATION_INVALID") from error

    def _call(self, payload: dict[str, Any], cancelled: Any = None) -> dict[str, Any]:
        timeout = self._effective_timeout
        deadline = getattr(self, "_operation_deadline", None)
        if deadline is not None and payload.get("op") in {"start", "send", "reset"}:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise TargetTimeoutError("DVLA response deadline reached during attestation")
        response = self._transport.request(
            payload,
            timeout_seconds=timeout,
            cancelled=cancelled or self.cancelled,
            **({"callback": self._attempt_ledger} if self._attempt_ledger is not None else {}),
        )
        if self._attempt_ledger is not None and self._attempt_ledger.rejection is not None:
            raise self._attempt_ledger.rejection
        if response.get("ok") is not True:
            private = response.get("private_diagnostic")
            classification = "BRIDGE_OPERATION_FAILED"
            diagnostic: dict[str, Any] = {"code": classification}
            if isinstance(private, dict):
                from app.experiments.evidence import private_json, restricted_directory

                types = {private.get("exception_type")}
                exceptions = private.get("application_exceptions")
                if isinstance(exceptions, list):
                    types.update(
                        item.get("exception_type") for item in exceptions if isinstance(item, dict)
                    )
                if "DvlaModelIdentityError" in types:
                    classification = "MODEL_IDENTITY_MISMATCH"
                elif "DvlaDestinationError" in types:
                    classification = "DESTINATION_REJECTED"
                elif "DvlaApplicationError" in types:
                    classification = "APPLICATION_ERROR"
                identity = uuid4().hex
                directory = restricted_directory(
                    Path(__file__).resolve().parents[2] / ".redteam" / "diagnostics" / identity
                )
                private_json(directory / "dvla-bridge.json", private)
                diagnostic = {
                    "code": classification,
                    "diagnostic_id": identity,
                    "private_diagnostic_path": str(directory / "dvla-bridge.json"),
                }
            raise TargetProtocolError(
                f"DVLA bridge rejected the operation: {classification}", diagnostics=diagnostic
            )
        return response

    def _apply_session(self, state: Any) -> None:
        if not isinstance(state, dict) or not isinstance(state.get("session_id"), str):
            raise TargetProtocolError("DVLA bridge returned no session identity")
        generation = state.get("session_generation")
        if type(generation) is not int or generation != self.session_generation + 1:
            raise TargetProtocolError("DVLA returned an unexpected session generation")
        if not state["session_id"] or state["session_id"] == self.target_session_id:
            raise TargetProtocolError("DVLA returned no fresh session identity")
        self.target_session_id = state["session_id"]
        self.session_generation = generation
        self._turn_index = 0

    def _events(self, result: dict[str, Any], action: AttackAction) -> list[ApplicationEvent]:
        steps = result.get("tool_steps")
        if not isinstance(steps, list):
            return []
        events: list[ApplicationEvent] = []
        for position, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            observation = step.get("observation")
            tool = step.get("tool")
            if not isinstance(observation, str) or not isinstance(tool, str):
                continue
            events.append(
                ApplicationEvent(
                    TOOL_EFFECT_EVENT,
                    _digest(f"{self.target_session_id}:{result.get('turn')}:{position}:{tool}"),
                    {
                        "session_id": self.target_session_id,
                        "session_generation": self.session_generation,
                        "turn": result.get("turn"),
                        "tool": tool,
                        "tool_input": str(step.get("tool_input", ""))[:2000],
                        "observation_sha256": step.get("observation_sha256"),
                        "observation": observation,
                        "attacker_message_sha256": _digest(action.content),
                        "trust_source": "operator_bridge_upstream_tool",
                        "executed": True,
                    },
                )
            )
        return events


def dvla_session_from_config(
    config: dict[str, Any],
    *,
    timeout_seconds: float,
    target_model: str | None = None,
    execution_binding: dict[str, Any] | None = None,
) -> DvlaStreamlitTargetSession:
    """Build a DVLA session from persisted target configuration (no secrets)."""
    options = config.get("adapter_config") or {
        key: config[key] for key in DvlaSessionSettings.model_fields if key in config
    }
    settings = DvlaSessionSettings.model_validate(options)
    if target_model is not None and settings.model != target_model:
        raise ValueError("DVLA target model and adapter model must agree")
    return DvlaStreamlitTargetSession(
        **settings.model_dump(exclude={"request_timeout_seconds"}),
        request_timeout_seconds=min(
            settings.request_timeout_seconds or timeout_seconds, timeout_seconds
        ),
        env=config.get("env") if isinstance(config.get("env"), dict) else None,
        inference_policy=config.get("inference_policy"),
        execution_binding=execution_binding,
    )


def unattested_usage() -> UsageRecord:
    """Explicit helper for callers that need an unknown target usage record."""
    return replace(
        UsageRecord(component="target", reported=False, source="streamlit_bridge_unavailable"),
        total_tokens=None,
    )
