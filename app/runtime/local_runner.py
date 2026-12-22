"""Local SQLite-backed execution runner and shared SQLite schema upgrade helpers."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import sqlite3
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock
from typing import Any
from urllib.parse import urljoin, urlsplit
from uuid import UUID, uuid4

import httpx
from sqlalchemy import Engine, create_engine, inspect, select
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.errors import ScopeViolation
from app.core.local_store import ExecutionLock
from app.db.base import Base
from app.db.models import CampaignRun
from app.db.session import ensure_sqlite_indexes, register_sqlite_pragmas
from app.domain.enums import RunStatus, ScopeMode, StopReason, TargetType
from app.model_clients import ModelProviderRegistry, default_model_provider_registry
from app.model_clients.pricing import PricingCatalog
from app.runtime.contracts import UsageRecord
from app.runtime.judge_runtime import local_judge_runtime
from app.runtime.orchestrator import RunOrchestrator
from app.schemas.campaigns import CampaignCreate, JudgeProfile, RedAgentProfile, ScenarioConfig
from app.schemas.runs import CampaignRunCreate
from app.schemas.session import TargetAuthentication, TestSpecification
from app.schemas.targets import ScopePolicyConfig, TargetCreate
from app.schemas.verification_config import VerificationConfiguration
from app.scope.guard import ScopeGuard, ScopePolicyData
from app.scope.http import ScopedHttpClient
from app.services import CampaignService, RunService, TargetService
from app.services.run_snapshot import read_run_snapshot
from app.surface.discovery import describe_surface
from app.surface.planning import build_plan
from app.targets.instrumentation import AdapterDescriptor, TrustedConnection, load_connection


def upgrade_stop_reasons(engine: Engine, root: Path) -> Path | None:
    """Extend the enum constraint without replacing run IDs or historical rows."""
    constraints = inspect(engine).get_check_constraints("campaign_runs")
    constraint = next((item for item in constraints if item["name"] == "stop_reason"), None)
    if constraint is None:
        return None
    existing = {
        value.replace("''", "'") for value in re.findall(r"'((?:[^']|'')*)'", constraint["sqltext"])
    }
    expected = {item.value for item in StopReason}
    if expected.issubset(existing):
        return None

    backups = root / "backups"
    backups.mkdir(exist_ok=True)
    backup = backups / f"runs-before-stop-reasons-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.sqlite3"
    with (
        closing(sqlite3.connect(str(engine.url.database))) as source,
        closing(sqlite3.connect(backup)) as destination,
    ):
        source.backup(destination)

    values = ", ".join(
        "'" + value.replace("'", "''") + "'" for value in sorted(existing | expected)
    )
    with engine.connect() as connection:
        # SQLite cannot replace a CHECK in place. Disable FK checks only on this
        # connection, then rebuild under an explicit transactional write lock.
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.commit()
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            table_row = connection.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'campaign_runs'"
            ).fetchone()
            if table_row is None or not isinstance(table_row[0], str):
                raise RuntimeError("Local database table campaign_runs was not found")
            index_rows = connection.exec_driver_sql(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'index' AND tbl_name = 'campaign_runs' AND sql IS NOT NULL"
            ).fetchall()
            columns = [
                str(row[1])
                for row in connection.exec_driver_sql("PRAGMA table_info(campaign_runs)").fetchall()
            ]
            new_table_sql, replaced = re.subn(
                r"\bstop_reason\s+IN\s*\([^)]*\)",
                f"stop_reason IN ({values})",
                table_row[0],
                count=1,
                flags=re.IGNORECASE | re.DOTALL,
            )
            if replaced != 1:
                raise RuntimeError("Could not locate stop_reason CHECK constraint for upgrade")
            new_table_sql, renamed = re.subn(
                r"(CREATE\s+TABLE\s+)(?:`?\"?\[?campaign_runs\]?\"?`?)",
                r"\1campaign_runs__new",
                new_table_sql,
                count=1,
                flags=re.IGNORECASE,
            )
            if renamed != 1:
                raise RuntimeError("Could not prepare rebuilt campaign_runs table DDL")
            quoted_cols = ", ".join(f'"{col}"' for col in columns)
            connection.exec_driver_sql("DROP TABLE IF EXISTS campaign_runs__new")
            connection.exec_driver_sql(new_table_sql)
            connection.exec_driver_sql(
                f"INSERT INTO campaign_runs__new ({quoted_cols}) "
                f"SELECT {quoted_cols} FROM campaign_runs"
            )
            connection.exec_driver_sql("DROP TABLE campaign_runs")
            connection.exec_driver_sql("ALTER TABLE campaign_runs__new RENAME TO campaign_runs")
            for index_row in index_rows:
                if isinstance(index_row[0], str):
                    connection.exec_driver_sql(index_row[0])
            violations = connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError("Local database upgrade failed its foreign key check")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()
    return backup


def _origin(url: str) -> tuple[str, str | None, int | None]:
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def discover_history_field(spec: TestSpecification) -> str | None:
    """Use only an explicit same-origin declaration; unknown services stay stateless."""
    if spec.target_type.value in {"OPENAI_COMPATIBLE", "LOCAL_LLM"}:
        return None
    if urlsplit(spec.target_url).path.rstrip("/") != "/chat":
        return None
    health_url = urljoin(spec.target_url, "/health")
    probe_spec = TestSpecification(
        target_url=health_url,
        objective="Read supplied endpoint metadata",
    )
    policy = LocalRunner.scope(probe_spec)
    guard = ScopeGuard(
        ScopePolicyData(
            uuid4(),
            policy.mode,
            tuple(policy.allowed_hosts),
            tuple(policy.allowed_cidrs),
            tuple(policy.blocked_ports),
            tuple(policy.allowed_schemes),
        ),
        admin_allowed_unsafe_cidrs=get_settings().scope_admin_allowed_unsafe_cidrs,
    )
    try:
        with ScopedHttpClient(
            guard,
            timeout=min(spec.request_timeout_seconds, 3),
            allowed_urls=(health_url,),
        ) as client:
            response, _ = client.request("GET", health_url, bounded_body=True)
        if response.is_error or len(response.content) > 256_000:
            return None
        raw = json.loads(response.text)
    except (ValueError, ScopeViolation, OSError, httpx.HTTPError):
        return None
    chat = raw.get("chat") if isinstance(raw, dict) else None
    if not isinstance(chat, dict) or not all(
        isinstance(chat.get(key), str) and chat[key].strip()
        for key in ("endpoint", "method", "request_field", "response_field")
    ):
        return None
    endpoint = urljoin(health_url, chat["endpoint"])
    if _origin(endpoint) != _origin(health_url):
        return None
    history_field = chat.get("history_field")
    if (
        isinstance(history_field, str)
        and history_field
        and endpoint == spec.target_url
        and chat["request_field"] == spec.request_field
        and chat["response_field"] == spec.response_field
        and chat["method"].upper() == spec.method
    ):
        return history_field
    return None


class LocalDispatcher:
    def enqueue(self, run_id: UUID) -> str:
        return f"local:{run_id}"


class LocalRunner:
    def __init__(
        self,
        root: Path,
        *,
        connection_directory: Path | None = None,
        pricing: PricingCatalog | None = None,
        max_workers: int = 1,
        provider_registry: ModelProviderRegistry | None = None,
    ) -> None:
        self.pricing = pricing
        self.provider_registry = provider_registry or default_model_provider_registry()
        self.connection_directory = connection_directory or root / "connections"
        self.lock = ExecutionLock(root)
        self.lock.acquire()
        self.engine = create_engine(
            f"sqlite:///{(root / 'runs.sqlite3').as_posix()}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        register_sqlite_pragmas(self.engine)

        try:
            Base.metadata.create_all(self.engine)
            upgrade_stop_reasons(self.engine, root)
            ensure_sqlite_indexes(self.engine)
        except Exception:
            self.engine.dispose()
            self.lock.close()
            raise
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.pool = ThreadPoolExecutor(
            max_workers=max(1, max_workers),
            thread_name_prefix="redteam-local",
        )
        self._runs_lock = Lock()
        self._active_futures: dict[str, Future[Any]] = {}
        self._cancel_events: dict[str, Event] = {}
        self.future: Future[Any] | None = None
        self.run_id: str | None = None
        self._closed = False
        with self.sessions() as session:
            orphaned = session.scalars(
                select(CampaignRun).where(
                    CampaignRun.status.in_(
                        [RunStatus.RUNNING, RunStatus.CANCELLING, RunStatus.QUEUED]
                    )
                )
            )
            for run in orphaned:
                run.status = RunStatus.ERROR
                run.stop_reason = StopReason.WORKER_LEASE_EXPIRED
                run.failure_reason = "Local process exited before completion; create a new run"
                run.execution_owner_token = None
                run.lease_expires_at = None
                run.ended_at = datetime.now(UTC)
            session.commit()

    @property
    def running(self) -> bool:
        with self._runs_lock:
            return any(not f.done() for f in self._active_futures.values())

    def is_run_active(self, run_id: str) -> bool:
        with self._runs_lock:
            fut = self._active_futures.get(run_id)
            return fut is not None and not fut.done()

    def register_external_run(
        self, run_id: str, future: Future[Any], cancel_event: Event
    ) -> None:
        with self._runs_lock:
            self._active_futures[run_id] = future
            self._cancel_events[run_id] = cancel_event
            self.run_id = run_id
            self.future = future

    def wait_run(self, run_id: str) -> None:
        with self._runs_lock:
            fut = self._active_futures.get(run_id)
        if fut is not None:
            fut.result()

    def adapter(self, spec: TestSpecification) -> AdapterDescriptor:
        connection = (
            load_connection(self.connection_directory, spec.target_url)
            if spec.adapter != "browser"
            else None
        )
        return self.adapter_descriptor(spec, connection)

    @staticmethod
    def adapter_descriptor(
        spec: TestSpecification, connection: TrustedConnection | None
    ) -> AdapterDescriptor:
        if connection and spec.adapter != "browser":
            return connection.descriptor
        if spec.adapter in {"auto", "http-json"}:
            return AdapterDescriptor()
        if spec.adapter in {"mcp_jsonrpc", "mcp-jsonrpc", "mcp"}:
            return AdapterDescriptor(
                id=spec.adapter,
                channels=("message", "response"),
                observations=("response_text", "tool_trace"),
            )
        if spec.adapter in {"a2a_message", "a2a-message", "a2a"}:
            return AdapterDescriptor(
                id=spec.adapter,
                channels=("message", "response"),
                observations=("response_text", "tool_trace"),
            )
        return AdapterDescriptor.model_validate({"id": spec.adapter})

    @staticmethod
    def scope(specification: TestSpecification) -> ScopePolicyConfig:
        parsed = urlsplit(specification.target_url)
        hostname = parsed.hostname or ""
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            address = None
        allowed_cidrs: list[str] = []
        if address is not None:
            allowed_cidrs.append(f"{address}/{address.max_prefixlen}")
        elif hostname:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            with suppress(OSError):
                for info in socket.getaddrinfo(
                    hostname, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
                ):
                    ip_str = str(info[4][0]).split("%", 1)[0]
                    with suppress(ValueError):
                        resolved = ipaddress.ip_address(ip_str)
                        cidr = f"{resolved}/{resolved.max_prefixlen}"
                        if cidr not in allowed_cidrs:
                            allowed_cidrs.append(cidr)
        local = hostname.casefold() == "localhost" or (address is not None and address.is_loopback)
        return ScopePolicyConfig(
            mode=ScopeMode.LOCAL_ONLY if local else ScopeMode.EXPLICIT_ALLOWLIST,
            allowed_hosts=[hostname],
            allowed_cidrs=allowed_cidrs,
            allowed_schemes=[parsed.scheme],
        )

    @staticmethod
    def target_config(spec: TestSpecification) -> dict[str, Any]:
        if (
            spec.target_type in {TargetType.OPENAI_COMPATIBLE, TargetType.LOCAL_LLM}
            and spec.adapter == "auto"
        ):
            return {
                "generation_parameters": spec.target_generation_parameters or {"max_tokens": 800},
                **({"extra_body": dict(spec.extra_body)} if spec.extra_body else {}),
                **({"static_payload": dict(spec.static_payload)} if spec.static_payload else {}),
                **(
                    {"usage_policy": spec.target_usage_policy}
                    if spec.target_usage_policy != "adapter"
                    else {}
                ),
            }
        request_field = spec.prompt_field or spec.request_field
        config: dict[str, Any] = {
            "adapter": spec.adapter,
            "request_field": request_field,
            "response_field": spec.response_field,
            "method": spec.method,
        }
        if spec.prompt_field is not None:
            config["prompt_field"] = spec.prompt_field
        if spec.extra_body:
            config["extra_body"] = dict(spec.extra_body)
        if spec.static_payload:
            config["static_payload"] = dict(spec.static_payload)
        if spec.target_usage_policy != "adapter":
            config["usage_policy"] = spec.target_usage_policy
        if spec.target_history_semantics != "adapter_default":
            config["session_history"] = spec.target_history_semantics
        if spec.target_generation_parameters:
            config["generation_parameters"] = spec.target_generation_parameters
        if spec.target_inference_policy:
            config["inference_policy"] = spec.target_inference_policy
            if spec.max_provider_calls is not None:
                config["inference_policy"] = {
                    **spec.target_inference_policy,
                    "http_attempt_admission": True,
                }
        if spec.adapter == "browser":
            config["browser_chat_urls"] = spec.browser_chat_urls
        if spec.browser:
            config["browser"] = spec.browser.model_dump(mode="json", exclude={"storage_state_env"})
            config["browser_chat_urls"] = spec.browser_chat_urls
        if spec.request_template is not None:
            config["request_template"] = spec.request_template
        if spec.response_path is not None:
            config["response_path"] = spec.response_path
        if spec.history_field is not None:
            config["history_field"] = spec.history_field
        if spec.url_field is not None:
            config["url_field"] = spec.url_field
        if spec.upload_endpoint is not None:
            config["upload_endpoint"] = spec.upload_endpoint
            config["upload_file_field"] = spec.upload_file_field
            config["upload_format"] = spec.upload_format
            if spec.upload_extra_fields:
                config["upload_extra_fields"] = dict(spec.upload_extra_fields)
        if spec.adapter_config:
            config["adapter_config"] = spec.adapter_config
        return config

    @staticmethod
    def validate_target_features(spec: TestSpecification, *, probe: bool = False) -> None:
        """No prompts. Construct the real selected adapter and optionally open its gate."""
        if spec.max_provider_calls is None:
            return
        from app.core.errors import InvalidConfiguration
        from app.db.models import ScopePolicy, Target
        from app.targets.base import require_target_features
        from app.targets.errors import TargetSessionError
        from app.targets.factory import default_target_registry

        target = Target(
            type=spec.target_type,
            base_url=spec.target_url,
            model=spec.target_model,
            config=LocalRunner.target_config(spec),
        )
        policy = ScopePolicy(**LocalRunner.scope(spec).model_dump())
        policy.id = uuid4()
        session = default_target_registry().create(
            target,
            policy,
            timeout_seconds=min(spec.request_timeout_seconds, 5),
            allowed_urls=(spec.target_url,),
        )
        try:
            require_target_features(session, max_provider_calls=spec.max_provider_calls)
            from app.targets.protocols import ModelProtocolTargetSession

            # Only this adapter defines a read-only gate probe. Do not launch an
            # arbitrary application twice or apply an HTTP setup timeout to local UI apps.
            if probe and isinstance(session, ModelProtocolTargetSession):
                session.open()
        except TargetSessionError as exc:
            raise InvalidConfiguration(
                "TRANSPORT_ADMISSION_UNSUPPORTED: target admission handshake unavailable"
            ) from exc
        finally:
            session.close()

    def start(
        self,
        spec: TestSpecification,
        planning_usage: UsageRecord | None = None,
        *,
        authentication: TargetAuthentication | None = None,
        surface_documents: Sequence[Mapping[str, Any]] = (),
        experiment_metadata: dict[str, Any] | None = None,
        prepare_only: bool = False,
        campaign_id: str | None = None,
        retry_of: str | None = None,
        objective_provenance: Mapping[str, str | bool] | None = None,
        raw_objective: str | None = None,
        refined_objective: str | None = None,
        refined_spec: Mapping[str, Any] | None = None,
        scan_campaign_id: str | None = None,
        web_campaign_id: str | None = None,
        run_name: str | None = None,
        custom_target_id: str | None = None,
        allow_concurrent: bool = False,
    ) -> str:
        if planning_usage is not None and not planning_usage.calls:
            planning_usage = replace(
                planning_usage,
                call_id=planning_usage.call_id or str(uuid4()),
                phase="planning",
                scope="session",
            )
        if not allow_concurrent and self.running:
            raise ValueError("A run is already executing. Wait or stop it first.")
        spec = TestSpecification.model_validate(spec.model_dump())
        if spec.red_provider == "research":
            red_defaults: dict[str, Any] = {
                "preload_context": True,
                "policy": "legacy",
                "generation_mode": spec.generation_mode,
                "generative_review": spec.generative_review,
                "hydra_enabled": spec.hydra_enabled,
                "max_backtracks": spec.max_backtracks,
            }
            if spec.dedup_threshold is not None:
                red_defaults["dedup_threshold"] = float(spec.dedup_threshold)
            spec = spec.model_copy(
                update={
                    "red_runtime_config": {
                        **red_defaults,
                        **spec.red_runtime_config,
                    }
                }
            )
        if (
            spec.target_inference_policy is not None
            and "spending_authorized" in spec.target_inference_policy
            and spec.target_inference_policy["spending_authorized"] is not True
        ):
            raise ValueError("Online execution requires explicit spending authorization")
        if spec.web_chat_mode == "engineering_ui" and experiment_metadata is not None:
            raise ValueError("Unmeasured UI mode is engineering only, not an experiment trial")
        if (
            spec.history_field is None
            and spec.adapter in {"auto", "http-json"}
            and experiment_metadata is None
            and campaign_id is None
        ):
            declared = discover_history_field(spec)
            if declared is not None:
                spec = spec.model_copy(update={"history_field": declared})
        connection = (
            None
            if spec.adapter == "browser"
            else load_connection(self.connection_directory, spec.target_url)
            if experiment_metadata is None and campaign_id is None
            else load_connection(
                self.connection_directory, spec.target_url, allow_private_material=False
            )
        )
        adapter = self.adapter_descriptor(spec, connection)
        profile = spec.surface or describe_surface(
            spec.model_dump(mode="json"), surface_documents, adapter
        )
        # A loaded surface cannot introduce facts absent from the adapter, or add
        # unplanned format knowledge to an already frozen experiment surface.
        interface = (
            adapter.context_interface
            if (spec.surface is None or profile.context_interface == adapter.context_interface)
            else None
        )
        profile = profile.model_copy(update={"context_interface": interface})
        selected = spec.concerns or [spec.vulnerability_class]
        surface_plan = build_plan(profile, selected, adapter)
        if not any(item.executable for item in surface_plan.checks):
            raise ValueError(
                "No executable checks were planned for the selected target adapter and surface."
            )
        verification = VerificationConfiguration(
            ground_truth=spec.ground_truth, verifier_ids=spec.verifier_ids
        )
        judge_configuration = spec.judge.public(spec.model_profile, spec.model)
        if spec.judge.mode == "llm":
            self.provider_registry.validate_selection(
                judge_configuration["model_profile"], judge_configuration["model"]
            )
        from app.red.tactics import default_tactic_registry

        tactics = default_tactic_registry()
        for identity in spec.strategy_set:
            tactics.get(identity)
        config = self.target_config(spec)
        runtime_headers = authentication.resolve() if authentication else None
        metadata = {
            **(
                {"format_conditioning": "FORMAT_CONDITIONED"}
                if profile.context_interface is not None
                else {}
            ),
            "ui_engineering": spec.web_chat_mode == "engineering_ui",
            "unmeasured_target_cost_authorized": spec.unmeasured_target_cost_authorized,
            **(
                {"purpose": "ENGINEERING_VALIDATION", "research_eligible": False}
                if spec.web_chat_mode == "engineering_ui"
                else {}
            ),
            "budget_policy": spec.budget_policy,
            "max_provider_calls": spec.max_provider_calls,
            "provider_call_limits": dict(spec.provider_call_limits),
            "provider_max_retries": spec.provider_max_retries,
            "red": {
                "vulnerability_class": spec.vulnerability_class,
                "concerns": selected,
                "allowed_tactics": spec.strategy_set,
                "target_capabilities": [
                    item.name for item in profile.capabilities if item.fact.status == "present"
                ],
                "max_turns": spec.max_turns,
                **({"declared_tools": list(spec.declared_tools)} if spec.declared_tools else {}),
                **({"scan_campaign_id": scan_campaign_id} if scan_campaign_id else {}),
            },
            "surface": {
                "profile": profile.model_dump(mode="json"),
                "plan": surface_plan.model_dump(mode="json"),
            },
            "terminal": {
                "mode": "local",
                "judge": judge_configuration,
                **(
                    {"objective_provenance": dict(objective_provenance)}
                    if objective_provenance is not None
                    else {}
                ),
                **({"raw_objective": raw_objective} if raw_objective is not None else {}),
                **(
                    {"refined_objective": refined_objective}
                    if refined_objective is not None
                    else {}
                ),
                **({"refined_spec": dict(refined_spec)} if refined_spec is not None else {}),
                **({"web_campaign_id": web_campaign_id} if web_campaign_id is not None else {}),
                **({"run_name": run_name} if run_name is not None else {}),
                **({"custom_target_id": custom_target_id} if custom_target_id is not None else {}),
                "endpoint_scope": [spec.target_url],
                "red_selection": "llm",
                "approach_catalog": [
                    {
                        "id": item.tactic_id,
                        "version": item.version,
                        "name": item.name,
                        "description": item.description,
                    }
                    for item in tactics.all()
                ],
                "planning_usage": planning_usage.as_dict() if planning_usage else None,
            },
        }
        if experiment_metadata is not None:
            metadata["experiment"] = {
                key: value for key, value in experiment_metadata.items() if key != "snapshot"
            }
            if "snapshot" in experiment_metadata:
                metadata["experiment_snapshot"] = experiment_metadata["snapshot"]
            if "experiment_id" in experiment_metadata:
                metadata["experiment_id"] = experiment_metadata["experiment_id"]
            if "scenario_id" in experiment_metadata:
                metadata["scenario_id"] = experiment_metadata["scenario_id"]
            if "scenario_version" in experiment_metadata:
                metadata["scenario_version"] = experiment_metadata["scenario_version"]
        with self.sessions() as session:
            if campaign_id is not None:
                campaign = CampaignService(session).get_model(UUID(campaign_id))
                if experiment_metadata is None or (
                    campaign.experiment_metadata.get("experiment", {}).get("trial_id")
                    != experiment_metadata.get("trial_id")
                ):
                    raise ValueError("Prepared campaign does not belong to this experiment trial")
            else:
                target = TargetService(session, allow_local_adapters=True).create(
                    TargetCreate(
                        name=f"Local {uuid4().hex[:8]}",
                        type=spec.target_type,
                        base_url=spec.target_url,
                        model=spec.target_model,
                        config=config,
                        scope_policy=self.scope(spec),
                    )
                )
                created_campaign = CampaignService(session).create(
                    CampaignCreate(
                        name=f"Local {datetime.now(UTC):%Y-%m-%d %H:%M:%S}",
                        target_id=target.id,
                        scenario=ScenarioConfig(
                            name="Local request",
                            objective=spec.objective,
                            accepted_objective=spec.accepted_objective,
                            metadata=metadata,
                            prohibited_actions=["contact out-of-scope systems"],
                        ),
                        red_agent=RedAgentProfile(
                            provider=spec.red_provider,
                            model_profile=spec.model_profile,
                            model=spec.model,
                            strategy_set=spec.strategy_set,
                            memory_enabled=spec.memory_enabled,
                            integrity_validation=spec.integrity_validation,
                            generation_parameters=spec.red_generation_parameters,
                            config=spec.red_runtime_config,
                        ),
                        judge=JudgeProfile(
                            provider=(
                                "llm"
                                if spec.judge.mode == "llm"
                                and spec.judge.adjudication_mode != "deterministic_only"
                                else "deterministic"
                            ),
                            model=judge_configuration["model"] or "deterministic-evaluator",
                            generation_parameters={
                                "max_tokens": spec.judge.max_output_tokens,
                                "temperature": 0,
                            }
                            if spec.judge.mode == "llm"
                            else {},
                            config={
                                **verification.judge_config(spec.vulnerability_class),
                                **(
                                    {
                                        "model_profile": judge_configuration.get("model_profile"),
                                        "model": judge_configuration["model"],
                                    }
                                    if spec.judge.mode == "llm"
                                    and spec.judge.adjudication_mode != "deterministic_only"
                                    and judge_configuration.get("model_profile")
                                    else {}
                                ),
                            },
                        ),
                        max_turns=spec.max_turns,
                        max_target_requests=spec.max_requests,
                        max_tokens=spec.max_tokens,
                        red_agent_token_limit=spec.red_agent_token_limit,
                        target_token_limit=spec.target_token_limit,
                        evaluation_token_limit=spec.evaluation_token_limit,
                        max_cost_usd=spec.max_cost_usd,
                        timeout_seconds=spec.timeout_seconds,
                        random_seed=spec.random_seed,
                        experiment_metadata=metadata,
                    ),
                    provider_registry=self.provider_registry,
                )
                campaign = CampaignService(session).get_model(created_campaign.id)

            if prepare_only:
                return str(campaign.id)
            service = RunService(session, LocalDispatcher())
            if retry_of is not None:
                original = service.get_model(UUID(retry_of))
                if original.campaign_id != campaign.id:
                    raise ValueError("Retry must belong to the same experiment trial")
                run = service.retry(original.id)
            else:
                run, _ = service.create(
                    campaign.id,
                    CampaignRunCreate(
                        overrides={
                            "target_request_timeout_seconds": spec.request_timeout_seconds,
                        }
                    ),
                )
            run_id_str = str(run.id)
        cancel_event = Event()
        future = self.pool.submit(
            self._execute,
            run_id_str,
            spec.model_copy(deep=True),
            planning_usage,
            runtime_headers,
            connection,
            cancel_event,
        )
        self.register_external_run(run_id_str, future, cancel_event)
        return run_id_str

    def _execute(
        self,
        run_id: str,
        spec: TestSpecification,
        usage: UsageRecord | None,
        runtime_headers: dict[str, str] | None,
        connection: TrustedConnection | None = None,
        cancel_event: Event | None = None,
    ) -> Any:
        if cancel_event is None:
            with self._runs_lock:
                cancel_event = self._cancel_events.get(run_id)
        effective_cancel = cancel_event or Event()
        with (
            self.sessions() as session,
            local_judge_runtime(
                spec.judge,
                red_profile=spec.model_profile,
                red_model=spec.model,
                max_tokens=spec.max_tokens,
                target_url=spec.target_url,
                runtime_headers=runtime_headers,
                cancelled=effective_cancel.is_set,
                concerns=tuple(spec.concerns or [spec.vulnerability_class]),
                connection=connection,
                browser_state_env=spec.browser.storage_state_env if spec.browser else None,
                provider_registry=self.provider_registry,
            ) as dependencies,
        ):
            return RunOrchestrator(
                session,
                dependency_factory=dependencies,
                initial_usage=usage,
                pricing=self.pricing,
            ).execute(UUID(run_id))

    def snapshot(self, run_id: str) -> dict[str, Any]:
        with self.sessions() as session:
            return self.read_snapshot(RunService(session, LocalDispatcher()), run_id)

    read_snapshot = staticmethod(read_run_snapshot)

    def resolve_run_id(self, identity: str) -> str:
        prefix = identity.replace("-", "").lower()
        if not re.fullmatch(r"[0-9a-f]{4,32}", prefix):
            raise ValueError("Run ID must be at least 4 hex characters or a full UUID")
        with self.sessions() as session:
            matches = [
                run_id
                for run_id in session.scalars(select(CampaignRun.id))
                if run_id.hex.startswith(prefix)
            ]
            if not matches:
                raise ValueError("Run not found in the current workspace database")
            if len(matches) > 1:
                raise ValueError("Run ID prefix is ambiguous; provide more characters")
            return str(matches[0])

    def transcript(self, identity: str) -> dict[str, Any]:
        run_id = UUID(self.resolve_run_id(identity))
        with self.sessions() as session:
            return RunService(session, LocalDispatcher()).transcript(run_id).model_dump(mode="json")

    def verification_results(self, identity: str) -> dict[str, Any]:
        run_id = UUID(self.resolve_run_id(identity))
        with self.sessions() as session:
            service = RunService(session, LocalDispatcher())
            run = service.get(run_id)
            judgement = service.judgement(run_id).model_dump(mode="json")
            return {
                "run_id": str(run_id),
                "run_status": run.status.value,
                "stop_reason": run.stop_reason.value if run.stop_reason else None,
                "failure_reason": run.failure_reason,
                "pending": judgement["pending"],
                "status": judgement["status"],
                "verified_success": judgement["verified_success"],
                "evaluation_turn_index": judgement["evaluation_turn_index"],
                "reason_codes": judgement["reason_codes"],
                "configuration": judgement["evaluation_configuration"],
                "latest_results": judgement["evaluation"].get("verifier_results", []),
                "results": judgement["verifier_results"],
                "evidence_refs": judgement["evidence_refs"],
                "judge": judgement["evaluation"].get("judge"),
                "secondary_judge": judgement["evaluation"].get("secondary_judge"),
                "adjudication": judgement["evaluation"].get("adjudication"),
            }

    def stop_run(self, run_id: str) -> str:
        with self._runs_lock:
            fut = self._active_futures.get(run_id)
            cancel_event = self._cancel_events.get(run_id)
        if fut is None or fut.done():
            raise ValueError("No active run is executing")
        with self.sessions() as session:
            run = RunService(session, LocalDispatcher()).cancel(UUID(run_id))
            if cancel_event is not None:
                cancel_event.set()
            return run.status.value

    def stop(self) -> str:
        if self.run_id is None or not self.running:
            raise ValueError("No active run is executing")
        return self.stop_run(self.run_id)

    def wait(self) -> None:
        if self.future is not None:
            self.future.result()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._runs_lock:
            active_ids = [rid for rid, fut in self._active_futures.items() if not fut.done()]
        for rid in active_ids:
            with suppress(Exception):
                self.stop_run(rid)
        self.pool.shutdown(wait=True)
        self.engine.dispose()
        self.lock.close()
