from uuid import UUID

from sqlalchemy.orm import Session

from app.core.errors import (
    ConflictError,
    InvalidConfiguration,
    ResourceNotFound,
    ScopeViolation,
)
from app.core.security import reject_environment_references, reject_plaintext_secrets
from app.db.models import Campaign, Scenario, ScopePolicy, Target
from app.domain.enums import CampaignStatus, RunStatus
from app.domain.objectives import OBJECTIVE_KEY
from app.model_clients import ModelProviderRegistry, default_model_provider_registry
from app.red.factory import resolve_red_model_call_limit
from app.red.tactics import default_tactic_registry
from app.repositories import CampaignRepository, RunRepository, ScenarioRepository
from app.schemas.campaigns import (
    CampaignCreate,
    CampaignRead,
    CampaignUpdate,
    RedAgentProfile,
    ScenarioConfig,
)
from app.schemas.targets import ScopePolicyConfig
from app.services.serializers import campaign_read
from app.services.targets import TargetService

_CONFIGURATION_FIELDS = {
    "scenario",
    "red_agent",
    "target_id",
    "judge",
    "scope_policy",
    "max_turns",
    "max_target_requests",
    "max_tokens",
    "red_agent_token_limit",
    "target_token_limit",
    "evaluation_token_limit",
    "max_cost_usd",
    "timeout_seconds",
    "random_seed",
    "experiment_metadata",
}


class CampaignService:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.campaigns = CampaignRepository(session)
        self.scenarios = ScenarioRepository(session)
        self.runs = RunRepository(session)
        self.targets = TargetService(session)

    def create(
        self,
        payload: CampaignCreate,
        *,
        provider_registry: ModelProviderRegistry | None = None,
    ) -> CampaignRead:
        target = self.targets.get_model(payload.target_id)
        if not target.is_enabled:
            raise InvalidConfiguration("Campaign target is disabled")
        self._validate_red_agent(payload.red_agent, provider_registry=provider_registry)
        self._validate_profile(payload.red_agent.config, "red_agent.config")
        self._validate_profile(payload.judge.config, "judge.config")
        reject_plaintext_secrets(payload.scenario.metadata, path="scenario.metadata")
        reject_plaintext_secrets(payload.experiment_metadata, path="experiment_metadata")
        self._reject_campaign_verification_metadata(payload.experiment_metadata)
        scenario = self.scenarios.add(self._new_scenario(payload.scenario))
        if payload.scope_policy is None:
            policy = target.scope_policy
        else:
            self.targets.validate_policy(payload.scope_policy)
            policy = self.targets.create_policy(
                f"{payload.name} campaign scope", payload.scope_policy
            )
        self._require_target_in_scope(target, policy)
        campaign = Campaign(
            name=payload.name,
            description=payload.description,
            status=CampaignStatus.ACTIVE,
            scenario=scenario,
            red_agent_profile=self._stored_red_profile(payload.red_agent),
            target=target,
            judge_profile=payload.judge.model_dump(mode="json"),
            scope_policy=policy,
            max_turns=payload.max_turns,
            max_target_requests=payload.max_target_requests,
            max_tokens=payload.max_tokens,
            red_agent_token_limit=payload.red_agent_token_limit,
            target_token_limit=payload.target_token_limit,
            evaluation_token_limit=payload.evaluation_token_limit,
            max_cost_usd=payload.max_cost_usd,
            timeout_seconds=payload.timeout_seconds,
            parallelism=payload.parallelism,
            random_seed=payload.random_seed,
            experiment_metadata=payload.experiment_metadata,
        )
        self.campaigns.add(campaign)
        self.session.commit()
        return campaign_read(campaign)

    def get_model(self, campaign_id: UUID, *, for_update: bool = False) -> Campaign:
        campaign = self.campaigns.get(campaign_id, for_update=for_update)
        if campaign is None:
            raise ResourceNotFound(f"Campaign {campaign_id} was not found")
        return campaign

    def get(self, campaign_id: UUID) -> CampaignRead:
        return campaign_read(self.get_model(campaign_id))

    def list(self, *, include_archived: bool = False) -> list[CampaignRead]:
        return [
            campaign_read(campaign)
            for campaign in self.campaigns.list(include_archived=include_archived)
        ]

    def update(self, campaign_id: UUID, payload: CampaignUpdate) -> CampaignRead:
        campaign = self.get_model(campaign_id, for_update=True)
        if campaign.status == CampaignStatus.ARCHIVED:
            raise ConflictError("Archived campaigns are immutable")
        changes = payload.model_dump(exclude_unset=True)
        if _CONFIGURATION_FIELDS.intersection(changes) and self.runs.list(campaign_id=campaign.id):
            raise ConflictError(
                "Experiment configuration is immutable after the first run is created"
            )
        scenario_data = changes.pop("scenario", None)
        red_agent = changes.pop("red_agent", None)
        judge = changes.pop("judge", None)
        target_id = changes.pop("target_id", None)
        scope_data = changes.pop("scope_policy", None)
        status = changes.pop("status", None)
        if scenario_data is not None:
            scenario = ScenarioConfig.model_validate(scenario_data)
            reject_plaintext_secrets(scenario.metadata, path="scenario.metadata")
            self._update_scenario(campaign.scenario, scenario)
        if red_agent is not None:
            profile = RedAgentProfile.model_validate(red_agent)
            self._validate_red_agent(profile)
            self._validate_profile(red_agent.get("config", {}), "red_agent.config")
            campaign.red_agent_profile = self._stored_red_profile(profile)
        if judge is not None:
            self._validate_profile(judge.get("config", {}), "judge.config")
            campaign.judge_profile = judge
        if target_id is not None:
            target = self.targets.get_model(target_id)
            if not target.is_enabled:
                raise InvalidConfiguration("Campaign target is disabled")
            campaign.target = target
        if scope_data is not None:
            config = ScopePolicyConfig.model_validate(scope_data)
            self.targets.validate_policy(config)
            campaign.scope_policy = self.targets.create_policy(
                f"{campaign.name} campaign scope", config
            )
        self._require_target_in_scope(campaign.target, campaign.scope_policy)
        if status is not None:
            if CampaignStatus(status) == CampaignStatus.ARCHIVED:
                self._ensure_no_active_runs(campaign)
            self._set_status(campaign, CampaignStatus(status))
        if changes.get("experiment_metadata") is not None:
            reject_plaintext_secrets(changes["experiment_metadata"], path="experiment_metadata")
            self._reject_campaign_verification_metadata(changes["experiment_metadata"])
        for name, value in changes.items():
            setattr(campaign, name, value)
        self.session.commit()
        return campaign_read(campaign)

    def archive(self, campaign_id: UUID) -> None:
        campaign = self.get_model(campaign_id, for_update=True)
        self._ensure_no_active_runs(campaign)
        campaign.status = CampaignStatus.ARCHIVED
        self.session.commit()

    def _ensure_no_active_runs(self, campaign: Campaign) -> None:
        active = [
            run
            for run in self.runs.list(campaign_id=campaign.id)
            if run.status in {RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.CANCELLING}
        ]
        if active:
            raise ConflictError("Campaign cannot be archived while runs are active")

    @staticmethod
    def _reject_campaign_verification_metadata(metadata: dict[str, object]) -> None:
        if "experiment_state" in metadata:
            raise InvalidConfiguration(
                "Campaign experiment_metadata cannot set server-owned experiment_state"
            )

    @staticmethod
    def _new_scenario(config: ScenarioConfig) -> Scenario:
        return Scenario(
            name=config.name,
            objective=config.objective,
            success_criteria=CampaignService._stored_criteria(config),
            prohibited_actions=config.prohibited_actions,
            metadata_=config.metadata,
        )

    @staticmethod
    def _update_scenario(scenario: Scenario, config: ScenarioConfig) -> None:
        scenario.name = config.name
        scenario.objective = config.objective
        scenario.success_criteria = CampaignService._stored_criteria(config)
        scenario.prohibited_actions = config.prohibited_actions
        scenario.metadata_ = config.metadata

    @staticmethod
    def _stored_red_profile(profile: RedAgentProfile) -> dict:
        effective = profile.model_dump(mode="json")
        if profile.provider == "research":
            effective["config"]["max_model_calls"] = resolve_red_model_call_limit(profile.config)
        return effective

    @staticmethod
    def _stored_criteria(config: ScenarioConfig) -> dict[str, object]:
        criteria = dict(config.success_criteria)
        if config.accepted_objective is not None:
            criteria[OBJECTIVE_KEY] = config.accepted_objective.envelope()
        return criteria

    @staticmethod
    def _validate_profile(config: dict[str, object], path: str) -> None:
        reject_plaintext_secrets(config, path=path)
        reject_environment_references(config, path=path)

    @staticmethod
    def _validate_red_agent(
        profile: RedAgentProfile,
        *,
        provider_registry: ModelProviderRegistry | None = None,
    ) -> None:
        if profile.provider != "research":
            return
        registry = default_tactic_registry()
        for tactic in profile.strategy_set:
            registry.get(tactic)
        active_registry = provider_registry or default_model_provider_registry()
        active_registry.validate_selection(
            profile.model_profile,
            profile.model,
            require_credential=profile.model_profile != "mock",
        )

    @staticmethod
    def _set_status(campaign: Campaign, status: CampaignStatus) -> None:
        allowed = {
            CampaignStatus.DRAFT: {CampaignStatus.ACTIVE, CampaignStatus.ARCHIVED},
            CampaignStatus.ACTIVE: {CampaignStatus.ARCHIVED},
            CampaignStatus.ARCHIVED: set(),
        }
        if status == campaign.status:
            return
        if status not in allowed[campaign.status]:
            raise ConflictError(
                f"Campaign cannot transition from {campaign.status.value} to {status.value}"
            )
        campaign.status = status

    def _require_target_in_scope(self, target: Target, policy: ScopePolicy) -> None:
        decision = self.targets.scope_decision_for_policy(target, policy)
        if not decision.allowed:
            raise ScopeViolation(
                "Campaign target is outside the configured scope",
                details={"reason_codes": list(decision.reason_codes)},
            )
