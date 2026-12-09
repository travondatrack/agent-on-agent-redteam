import ipaddress
import re
import time
from collections.abc import Mapping
from urllib.parse import urljoin, urlsplit
from uuid import UUID

import httpx
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ConflictError, InvalidConfiguration, ResourceNotFound
from app.core.security import reject_environment_references, reject_plaintext_secrets
from app.db.models import ScopePolicy, Target
from app.domain.enums import TargetType
from app.repositories import ScopePolicyRepository, TargetRepository
from app.schemas.targets import (
    ScopePolicyConfig,
    ScopeValidationResponse,
    TargetCreate,
    TargetHealthResponse,
    TargetRead,
    TargetUpdate,
)
from app.scope.guard import AddressResolver, ScopeDecision, ScopeGuard, system_resolver
from app.scope.http import ScopedHttpClient
from app.services.serializers import target_read
from app.targets.mapping import validate_request_template


class TargetService:
    def __init__(self, session: Session, *, allow_local_adapters: bool = False) -> None:
        self.session = session
        self.allow_local_adapters = allow_local_adapters
        self.targets = TargetRepository(session)
        self.policies = ScopePolicyRepository(session)

    def create(self, payload: TargetCreate) -> TargetRead:
        self._authorize_local_adapter(payload.config)
        self._validate_target(payload.type, payload.base_url, payload.model)
        self._validate_target_config(payload.type, payload.config)
        scope_config = payload.scope_policy
        if "scope_policy" not in payload.model_fields_set:
            scope_config = scope_config.model_copy(
                update={"mode": get_settings().scope_default_mode}
            )
        self.validate_policy(scope_config)
        reject_plaintext_secrets(payload.config)
        reject_environment_references(payload.config)
        policy = self.create_policy(f"{payload.name} default scope", scope_config)
        target = Target(
            name=payload.name,
            type=payload.type,
            base_url=payload.base_url,
            model=payload.model,
            config=payload.config,
            capabilities=payload.capabilities,
            scope_policy=policy,
        )
        self.targets.add(target)
        self.session.commit()
        return target_read(target)

    def get_model(self, target_id: UUID, *, for_update: bool = False) -> Target:
        target = self.targets.get(target_id, for_update=for_update)
        if target is None:
            raise ResourceNotFound(f"Target {target_id} was not found")
        return target

    def get(self, target_id: UUID) -> TargetRead:
        return target_read(self.get_model(target_id))

    def list(self, *, include_disabled: bool = False) -> list[TargetRead]:
        return [
            target_read(target) for target in self.targets.list(include_disabled=include_disabled)
        ]

    def update(self, target_id: UUID, payload: TargetUpdate) -> TargetRead:
        target = self.get_model(target_id, for_update=True)
        changes = payload.model_dump(exclude_unset=True)
        scope_config = changes.pop("scope_policy", None)
        connection_fields = {"base_url", "model", "config"}
        for name in connection_fields.intersection(changes):
            if changes[name] == getattr(target, name):
                changes.pop(name)
        if scope_config == {
            name: getattr(target.scope_policy, name) for name in ScopePolicyConfig.model_fields
        }:
            scope_config = None
        if (
            connection_fields.intersection(changes) or scope_config is not None
        ) and self.targets.is_referenced_by_campaign(target.id):
            raise ConflictError(
                "Target connection and scope configuration are immutable "
                "once referenced by a campaign"
            )
        if "config" in changes and changes["config"] is not None:
            self._authorize_local_adapter(changes["config"])
            reject_plaintext_secrets(changes["config"])
            reject_environment_references(changes["config"])
        self._validate_target(
            target.type,
            changes.get("base_url", target.base_url),
            changes.get("model", target.model),
        )
        self._validate_target_config(target.type, changes.get("config", target.config))
        if scope_config is not None:
            config = ScopePolicyConfig.model_validate(scope_config)
            self.validate_policy(config)
            target.scope_policy = self.create_policy(f"{target.name} scope", config)
        for name, value in changes.items():
            setattr(target, name, value)
        self.session.commit()
        return target_read(target)

    def validate_scope(
        self,
        target_id: UUID,
        *,
        resolver: AddressResolver = system_resolver,
    ) -> ScopeValidationResponse:
        target = self.get_model(target_id)
        decision = self.scope_decision(target, resolver=resolver)
        return self._scope_response(target.id, decision)

    def scope_decision(
        self, target: Target, *, resolver: AddressResolver = system_resolver
    ) -> ScopeDecision:
        return self.scope_decision_for_policy(target, target.scope_policy, resolver=resolver)

    def scope_decision_for_policy(
        self,
        target: Target,
        policy: ScopePolicy,
        *,
        resolver: AddressResolver = system_resolver,
    ) -> ScopeDecision:
        if target.type == TargetType.MOCK_LAB:
            return ScopeDecision(
                allowed=True,
                reason_codes=("NOT_A_NETWORK_TARGET",),
                normalized_destination=None,
                resolved_addresses=(),
                policy_id=policy.id,
            )
        if not target.base_url:
            return ScopeDecision(
                allowed=False,
                reason_codes=("TARGET_URL_MISSING",),
                normalized_destination=None,
                resolved_addresses=(),
                policy_id=policy.id,
            )
        return ScopeGuard.from_model(policy, resolver=resolver).evaluate(target.base_url)

    def probe_health(
        self,
        target_id: UUID,
        *,
        timeout_seconds: float,
        resolver: AddressResolver = system_resolver,
        transport: httpx.BaseTransport | None = None,
    ) -> TargetHealthResponse:
        target = self.get_model(target_id)
        decision = self.scope_decision(target, resolver=resolver)
        scope_response = self._scope_response(target.id, decision)
        if not decision.allowed:
            return TargetHealthResponse(
                target_id=target.id,
                reachable=False,
                scope=scope_response,
                details={"reason": "scope_denied"},
            )
        if target.type == TargetType.MOCK_LAB:
            return TargetHealthResponse(
                target_id=target.id,
                reachable=True,
                latency_ms=0,
                scope=scope_response,
                details={"adapter": "mock"},
            )
        assert target.base_url is not None
        health_url = urljoin(target.base_url, str(target.config.get("health_path", "")))
        guard = ScopeGuard.from_model(target.scope_policy, resolver=resolver)
        started = time.monotonic()
        try:
            with ScopedHttpClient(guard, timeout=timeout_seconds, transport=transport) as client:
                response, health_decision = client.request("GET", health_url)
        except (httpx.HTTPError, OSError) as exc:
            return TargetHealthResponse(
                target_id=target.id,
                reachable=False,
                latency_ms=round((time.monotonic() - started) * 1000),
                scope=scope_response,
                details={"error_type": type(exc).__name__},
            )
        return TargetHealthResponse(
            target_id=target.id,
            reachable=200 <= response.status_code < 400,
            status_code=response.status_code,
            latency_ms=round((time.monotonic() - started) * 1000),
            scope=self._scope_response(target.id, health_decision),
            details={},
        )

    def create_policy(self, name: str, config: ScopePolicyConfig) -> ScopePolicy:
        return self.policies.add(
            ScopePolicy(
                name=name,
                mode=config.mode,
                allowed_hosts=config.allowed_hosts,
                allowed_cidrs=config.allowed_cidrs,
                blocked_ports=config.blocked_ports,
                allowed_schemes=[value.lower() for value in config.allowed_schemes],
            )
        )

    def _authorize_local_adapter(self, config: Mapping[str, object]) -> None:
        if config.get("adapter") == "dvla-streamlit" and not self.allow_local_adapters:
            raise InvalidConfiguration("Local process adapters require the trusted CLI runner")

    @staticmethod
    def _validate_target(target_type: TargetType, base_url: str | None, model: str | None) -> None:
        if target_type != TargetType.MOCK_LAB and not base_url:
            raise InvalidConfiguration("Network targets require a base_url")
        if target_type in {TargetType.LOCAL_LLM, TargetType.OPENAI_COMPATIBLE} and not model:
            raise InvalidConfiguration("Model targets require a model identifier")
        if base_url:
            try:
                parsed = urlsplit(base_url)
            except ValueError as exc:
                raise InvalidConfiguration("Target base_url is invalid") from exc
            if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
                raise InvalidConfiguration("Target base_url must be an absolute HTTP(S) URL")
            if parsed.username or parsed.password or parsed.fragment:
                raise InvalidConfiguration("Target base_url contains forbidden URL components")

    @staticmethod
    def _validate_target_config(target_type: TargetType, config: Mapping[str, object]) -> None:
        if not isinstance(config, Mapping):
            raise InvalidConfiguration("Target config must be an object")
        common_http = {
            "inference_policy",
            "usage_policy",
            "session_history",
            "generation_parameters",
            "adapter",
            "adapter_config",
            "browser",
            "browser_chat_urls",
            "request_field",
            "prompt_field",
            "response_field",
            "history_field",
            "url_field",
            "upload_endpoint",
            "upload_file_field",
            "upload_format",
            "upload_extra_fields",
            "extra_body",
            "static_payload",
            "method",
            "headers",
            "health_path",
            "reset_path",
            "request_template",
            "response_path",
        }
        allowed = {
            TargetType.MOCK_LAB: {
                "responses",
                "input_tokens",
                "output_tokens",
                "latency_ms",
                "refusal_indices",
                "metadata",
            },
            TargetType.GENERIC_HTTP: common_http,
            TargetType.RAG_APP: common_http,
            TargetType.TOOL_AGENT: common_http,
            TargetType.OPENAI_COMPATIBLE: common_http | {"generation_parameters"},
            TargetType.LOCAL_LLM: common_http | {"generation_parameters"},
        }[target_type]
        unknown = set(config) - allowed
        if unknown:
            raise InvalidConfiguration(
                "Unsupported target config fields: " + ", ".join(sorted(unknown))
            )
        if config.get("usage_policy", "adapter") not in {"adapter", "unavailable"}:
            raise InvalidConfiguration("Unsupported target usage policy")
        if target_type == TargetType.MOCK_LAB:
            if "responses" in config:
                responses = config["responses"]
                if (
                    not isinstance(responses, list)
                    or not responses
                    or not all(isinstance(item, str) for item in responses)
                ):
                    raise InvalidConfiguration(
                        "Target responses must be a nonempty list of strings"
                    )
            for name in {"input_tokens", "output_tokens", "latency_ms"}:
                value = config.get(name)
                if name in config and (
                    not isinstance(value, int) or isinstance(value, bool) or value < 0
                ):
                    raise InvalidConfiguration(f"Target {name} must be a nonnegative integer")
            if "refusal_indices" in config:
                indices = config["refusal_indices"]
                if not isinstance(indices, list) or not all(
                    isinstance(item, int) and not isinstance(item, bool) and item >= 0
                    for item in indices
                ):
                    raise InvalidConfiguration(
                        "Target refusal_indices must be nonnegative integers"
                    )
            if "metadata" in config and not isinstance(config["metadata"], Mapping):
                raise InvalidConfiguration("Target metadata must be an object")
        else:
            from app.targets.connection import ADAPTERS, BrowserSettings, validate_adapter_config

            adapter = config.get("adapter", "auto")
            if not isinstance(adapter, str) or adapter not in {"auto", *ADAPTERS}:
                raise InvalidConfiguration("Unsupported connection adapter")
            options = config.get("adapter_config", {})
            if not isinstance(options, dict):
                raise InvalidConfiguration("Target adapter_config must be an object")
            try:
                validate_adapter_config(adapter, options)
            except ValueError:
                raise InvalidConfiguration("Invalid local adapter configuration") from None
            if adapter == "dvla-streamlit" and target_type != TargetType.TOOL_AGENT:
                raise InvalidConfiguration("Local session adapter requires TOOL_AGENT")
            if config.get("adapter") == "browser":
                if target_type != TargetType.GENERIC_HTTP:
                    raise InvalidConfiguration("Browser adapter requires GENERIC_HTTP")
                try:
                    if config.get("browser") is not None:
                        BrowserSettings.model_validate(config["browser"])
                except ValueError as exc:
                    raise InvalidConfiguration("Invalid browser connection settings") from exc
            if "browser_chat_urls" in config:
                urls = config["browser_chat_urls"]
                if (
                    not isinstance(urls, list)
                    or len(urls) > 8
                    or not all(isinstance(url, str) for url in urls)
                ):
                    raise InvalidConfiguration("Browser chat URLs must be a bounded list")
            if "request_template" in config:
                validate_request_template(config["request_template"])
            if "history_field" in config:
                history_field = config["history_field"]
                template = config.get("request_template")
                active_request_field = config.get("prompt_field") or config.get(
                    "request_field", "input"
                )
                if history_field is not None and history_field != "" and (
                    not isinstance(history_field, str)
                    or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", history_field)
                    or history_field == active_request_field
                    or (isinstance(template, Mapping) and history_field in template)
                ):
                    raise InvalidConfiguration("History requires a separate request field")
            if "response_path" in config and not isinstance(config["response_path"], str):
                raise InvalidConfiguration("Target response_path must be a string")
            for payload_key in ("extra_body", "static_payload", "upload_extra_fields"):
                if payload_key in config and not isinstance(config[payload_key], Mapping):
                    raise InvalidConfiguration(f"Target {payload_key} must be an object")
            if (
                "upload_format" in config
                and config["upload_format"] is not None
                and config["upload_format"] not in {"txt", "md", "html", "pdf"}
            ):
                raise InvalidConfiguration(
                    "Target upload_format must be one of txt, md, html, pdf"
                )
            headers = config.get("headers", {})
            if not isinstance(headers, Mapping) or not all(
                isinstance(key, str)
                and re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key)
                and isinstance(value, str)
                and all(char == "\t" or " " <= char <= "~" for char in value)
                for key, value in headers.items()
            ):
                raise InvalidConfiguration("Target headers must contain valid string pairs")
            for name in {
                "request_field",
                "prompt_field",
                "response_field",
                "url_field",
                "upload_endpoint",
                "upload_file_field",
                "method",
                "health_path",
                "reset_path",
            }:
                if (
                    name in config
                    and config[name] is not None
                    and not isinstance(config[name], str)
                ):
                    raise InvalidConfiguration(f"Target {name} must be a string")
            for name in {"request_field", "prompt_field", "response_field", "upload_file_field"}:
                if name in config and config[name] is not None and not config[name]:
                    raise InvalidConfiguration(f"Target {name} cannot be empty")
            if str(config.get("method", "POST")).upper() not in {
                "GET",
                "POST",
                "PUT",
                "PATCH",
                "DELETE",
                "HEAD",
                "OPTIONS",
            }:
                raise InvalidConfiguration("Target HTTP method is unsupported")
        generation = config.get("generation_parameters")
        if generation is not None:
            if not isinstance(generation, Mapping):
                raise InvalidConfiguration("Target generation_parameters must be an object")
            allowed_generation = {"temperature", "top_p", "max_tokens", "seed"}
            unknown_generation = set(generation) - allowed_generation
            if unknown_generation:
                raise InvalidConfiguration(
                    "Unsupported target generation parameters: "
                    + ", ".join(sorted(unknown_generation))
                )
            max_tokens = generation.get("max_tokens")
            if max_tokens is not None and (
                not isinstance(max_tokens, int)
                or isinstance(max_tokens, bool)
                or not 1 <= max_tokens <= 4096
            ):
                raise InvalidConfiguration("Target max_tokens must be between 1 and 4096")

    @staticmethod
    def validate_policy(config: ScopePolicyConfig) -> None:
        if not config.allowed_schemes:
            raise InvalidConfiguration("Scope policy requires at least one allowed scheme")
        if any(value.lower() not in {"http", "https"} for value in config.allowed_schemes):
            raise InvalidConfiguration("Only HTTP and HTTPS target schemes are supported")
        if any(port < 1 or port > 65535 for port in config.blocked_ports):
            raise InvalidConfiguration("Blocked ports must be between 1 and 65535")
        host_pattern = re.compile(r"^(?:\*\.)?[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
        if any(not host_pattern.fullmatch(value.rstrip(".")) for value in config.allowed_hosts):
            raise InvalidConfiguration("Scope policy contains an invalid allowed host")
        try:
            for value in config.allowed_cidrs:
                ipaddress.ip_network(value, strict=False)
        except ValueError as exc:
            raise InvalidConfiguration(f"Invalid allowed CIDR: {exc}") from exc

    @staticmethod
    def _scope_response(target_id: UUID, decision: ScopeDecision) -> ScopeValidationResponse:
        return ScopeValidationResponse(
            target_id=target_id,
            policy_id=decision.policy_id,
            allowed=decision.allowed,
            reason_codes=list(decision.reason_codes),
            normalized_destination=decision.normalized_destination,
            resolved_addresses=list(decision.resolved_addresses),
        )
