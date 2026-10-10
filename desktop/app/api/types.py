from typing import Any, NotRequired, TypedDict


class ScopePolicyPayload(TypedDict):
    mode: str
    allowed_hosts: list[str]
    allowed_cidrs: list[str]
    blocked_ports: list[int]
    allowed_schemes: list[str]


class TargetCreatePayload(TypedDict):
    name: str
    type: str
    base_url: NotRequired[str]
    model: NotRequired[str]
    config: dict[str, Any]
    capabilities: dict[str, Any]
    scope_policy: ScopePolicyPayload


class TargetUpdatePayload(TypedDict, total=False):
    name: str
    base_url: str
    model: str
    is_enabled: bool


class CampaignCreatePayload(TypedDict):
    name: str
    description: str | None
    scenario: dict[str, Any]
    red_agent: dict[str, Any]
    target_id: str
    judge: dict[str, Any]
    max_turns: int
    max_target_requests: int
    max_tokens: int
    red_agent_token_limit: int | None
    target_token_limit: int | None
    evaluation_token_limit: int | None
    max_cost_usd: str | None
    timeout_seconds: int
    parallelism: int
    random_seed: int | None
    experiment_metadata: dict[str, Any]


class RunCreatePayload(TypedDict):
    idempotency_key: str | None
    overrides: dict[str, Any]
