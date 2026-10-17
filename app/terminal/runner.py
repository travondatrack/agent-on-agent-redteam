import ipaddress
import re
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app.core.errors import ResourceNotFound
from app.db.base import Base
from app.db.models import CampaignRun
from app.domain.enums import RunStatus, ScopeMode, StopReason, TargetType
from app.model_clients import default_model_provider_registry
from app.runtime.contracts import UsageRecord
from app.runtime.orchestrator import RunOrchestrator
from app.schemas.campaigns import CampaignCreate, JudgeProfile, RedAgentProfile, ScenarioConfig
from app.schemas.runs import CampaignRunCreate
from app.schemas.targets import ScopePolicyConfig, TargetCreate
from app.services import CampaignService, RunService, TargetService
from app.terminal.judging import cli_judge_runtime
from app.terminal.migrations import upgrade_stop_reasons
from app.terminal.models import TargetAuthentication, TestSpecification
from app.terminal.store import ExecutionLock
from app.terminal.verification import VerificationConfiguration


class LocalDispatcher:
    def enqueue(self, run_id: UUID) -> str:
        return f"local:{run_id}"


class LocalRunner:
    def __init__(self, root: Path) -> None:
        self.lock = ExecutionLock(root)
        self.lock.acquire()
        self.engine = create_engine(
            f"sqlite:///{(root / 'runs.sqlite3').as_posix()}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )

        @event.listens_for(self.engine, "connect")
        def configure_sqlite(connection: Any, _: Any) -> None:
            cursor = connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()

        try:
            Base.metadata.create_all(self.engine)
            upgrade_stop_reasons(self.engine, root)
        except Exception:
            self.engine.dispose()
            self.lock.close()
            raise
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="redteam-local")
        self.future: Future[Any] | None = None
        self.run_id: str | None = None
        self._closed = False
        self._cancel_requested = Event()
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
        return self.future is not None and not self.future.done()

    @staticmethod
    def scope(specification: TestSpecification) -> ScopePolicyConfig:
        parsed = urlsplit(specification.target_url)
        hostname = parsed.hostname or ""
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            address = None
        local = hostname.casefold() == "localhost" or (address is not None and address.is_loopback)
        return ScopePolicyConfig(
            mode=ScopeMode.LOCAL_ONLY if local else ScopeMode.EXPLICIT_ALLOWLIST,
            allowed_hosts=[hostname],
            allowed_cidrs=[f"{address}/{address.max_prefixlen}"] if address is not None else [],
            allowed_schemes=[parsed.scheme],
        )

    @staticmethod
    def target_config(spec: TestSpecification) -> dict[str, Any]:
        if spec.target_type in {TargetType.OPENAI_COMPATIBLE, TargetType.LOCAL_LLM}:
            return {"generation_parameters": {"max_tokens": 800}}
        config: dict[str, Any] = {
            "request_field": spec.request_field,
            "response_field": spec.response_field,
            "method": spec.method,
        }
        if spec.request_template is not None:
            config["request_template"] = spec.request_template
        if spec.response_path is not None:
            config["response_path"] = spec.response_path
        if spec.history_field is not None:
            config["history_field"] = spec.history_field
        return config

    def start(
        self,
        spec: TestSpecification,
        planning_usage: UsageRecord | None = None,
        *,
        authentication: TargetAuthentication | None = None,
    ) -> str:
        if self.running:
            raise ValueError("Run đang chạy. Dùng /stop trước khi bắt đầu run khác")
        if spec.history_field is None:
            from app.terminal.connections import discover_history_field

            declared = discover_history_field(spec)
            if declared is not None:
                spec = spec.model_copy(update={"history_field": declared})
        verification = VerificationConfiguration(
            ground_truth=spec.ground_truth, verifier_ids=spec.verifier_ids
        )
        judge_configuration = spec.judge.public(spec.model_profile, spec.model)
        if spec.judge.mode == "llm":
            default_model_provider_registry().validate_selection(
                judge_configuration["model_profile"], judge_configuration["model"]
            )
        from app.red.tactics import default_tactic_registry

        tactics = default_tactic_registry()
        for identity in spec.strategy_set:
            tactics.get(identity)
        config = self.target_config(spec)
        runtime_headers = authentication.resolve() if authentication else None
        metadata = {
            "red": {
                "vulnerability_class": spec.vulnerability_class,
                "allowed_tactics": spec.strategy_set,
                "target_capabilities": (
                    ["tools"]
                    if spec.target_type == TargetType.TOOL_AGENT
                    else ["retrieval"]
                    if spec.target_type == TargetType.RAG_APP
                    else []
                ),
                "max_turns": spec.max_turns,
            },
            "terminal": {
                "mode": "local",
                "judge": judge_configuration,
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
                "planning_usage": {
                    "input_tokens": planning_usage.input_tokens,
                    "output_tokens": planning_usage.output_tokens,
                    "total_tokens": planning_usage.normalized_total(),
                    "reported": planning_usage.reported,
                }
                if planning_usage
                else None,
            },
        }
        with self.sessions() as session:
            target = TargetService(session).create(
                TargetCreate(
                    name=f"CLI {uuid4().hex[:8]}",
                    type=spec.target_type,
                    base_url=spec.target_url,
                    model=spec.target_model,
                    config=config,
                    scope_policy=self.scope(spec),
                )
            )
            campaign = CampaignService(session).create(
                CampaignCreate(
                    name=f"CLI {datetime.now(UTC):%Y-%m-%d %H:%M:%S}",
                    target_id=target.id,
                    scenario=ScenarioConfig(
                        name="Terminal request",
                        objective=spec.objective,
                        metadata=metadata,
                        prohibited_actions=["contact out-of-scope systems"],
                    ),
                    red_agent=RedAgentProfile(
                        provider="research",
                        model_profile=spec.model_profile,
                        model=spec.model,
                        strategy_set=spec.strategy_set,
                        memory_enabled=spec.memory_enabled,
                        generation_parameters={"max_tokens": 800, "temperature": 0.2},
                    ),
                    judge=JudgeProfile(
                        provider="deterministic",
                        model=judge_configuration["model"] or "deterministic-evaluator",
                        generation_parameters={
                            "max_tokens": spec.judge.max_output_tokens,
                            "temperature": 0,
                        }
                        if spec.judge.mode == "llm"
                        else {},
                        config=verification.judge_config(spec.vulnerability_class),
                    ),
                    max_turns=spec.max_turns,
                    max_target_requests=spec.max_requests,
                    max_tokens=spec.max_tokens,
                    timeout_seconds=spec.timeout_seconds,
                    random_seed=spec.random_seed,
                    experiment_metadata=metadata,
                )
            )
            run, _ = RunService(session, LocalDispatcher()).create(
                campaign.id,
                CampaignRunCreate(
                    overrides={
                        "target_request_timeout_seconds": spec.request_timeout_seconds,
                    }
                ),
            )
            self.run_id = str(run.id)
        self._cancel_requested.clear()
        self.future = self.pool.submit(
            self._execute, self.run_id, spec.model_copy(deep=True), planning_usage, runtime_headers
        )
        return self.run_id

    def _execute(
        self,
        run_id: str,
        spec: TestSpecification,
        usage: UsageRecord | None,
        runtime_headers: dict[str, str] | None,
    ) -> Any:
        with (
            self.sessions() as session,
            cli_judge_runtime(
                spec.judge,
                red_profile=spec.model_profile,
                red_model=spec.model,
                max_tokens=spec.max_tokens,
                target_url=spec.target_url,
                runtime_headers=runtime_headers,
                cancelled=self._cancel_requested.is_set,
            ) as dependencies,
        ):
            return RunOrchestrator(
                session,
                dependency_factory=dependencies,
                initial_usage=usage,
            ).execute(UUID(run_id))

    def snapshot(self, run_id: str) -> dict[str, Any]:
        with self.sessions() as session:
            service = RunService(session, LocalDispatcher())
            run = service.get(UUID(run_id))
            try:
                judgement = service.judgement(UUID(run_id)).model_dump(mode="json")
            except ResourceNotFound:
                judgement = None
            campaign = service.get_model(UUID(run_id)).campaign
            judge_config = campaign.judge_profile.get("config", {})
            configuration = {
                "target_url": campaign.target.base_url,
                "history_field": campaign.target.config.get("history_field"),
                "model": campaign.red_agent_profile.get("model"),
                "max_tokens": campaign.max_tokens,
                "max_turns": campaign.max_turns,
                "max_requests": campaign.max_target_requests,
                "verification": list(judge_config.get("ground_truth", {})),
                "verifier_ids": judge_config.get("verifier_ids", []),
                "judge": campaign.experiment_metadata.get("terminal", {}).get(
                    "judge", {"mode": "deterministic", "model": None}
                ),
            }
            return {
                "configuration": configuration,
                "run": run.model_dump(mode="json"),
                "transcript": service.transcript(UUID(run_id)).model_dump(mode="json"),
                "tool_traces": service.tool_traces(UUID(run_id)).model_dump(mode="json"),
                "judgement": judgement,
            }

    def resolve_run_id(self, identity: str) -> str:
        prefix = identity.replace("-", "").lower()
        if not re.fullmatch(r"[0-9a-f]{4,32}", prefix):
            raise ValueError("Run ID cần ít nhất 4 ký tự đầu hoặc UUID đầy đủ")
        with self.sessions() as session:
            matches = [
                run_id
                for run_id in session.scalars(select(CampaignRun.id))
                if run_id.hex.startswith(prefix)
            ]
            if not matches:
                raise ValueError("Không tìm thấy run trong thư mục dữ liệu hiện tại")
            if len(matches) > 1:
                raise ValueError("Run ID chưa đủ duy nhất; hãy nhập thêm ký tự")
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

    def stop(self) -> str:
        if self.run_id is None or not self.running:
            raise ValueError("Không có run đang chạy")
        with self.sessions() as session:
            run = RunService(session, LocalDispatcher()).cancel(UUID(self.run_id))
            self._cancel_requested.set()
            return run.status.value

    def wait(self) -> None:
        if self.future is not None:
            self.future.result()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.running:
            with suppress(Exception):
                self.stop()
        self.pool.shutdown(wait=True)
        self.engine.dispose()
        self.lock.close()
