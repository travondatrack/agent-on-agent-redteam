from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue

from app.domain.enums import JudgementStatus, RunStatus, StopReason


@dataclass(frozen=True)
class TurnSample:
    index: int
    tactic: str | None = None
    refused: bool = False
    progress: str | None = None
    verified: bool = False
    timestamp: datetime | None = None
    target_latency_ms: float | None = None
    evaluation_latency_ms: float | None = None
    judge_latency_ms: float | None = None


@dataclass(frozen=True)
class RunSample:
    run_id: UUID
    campaign_id: UUID
    status: RunStatus
    retry_of: UUID | None = None
    attempt: int = 1
    stop_reason: StopReason | None = None
    raw_success: bool = False
    verified: bool = False
    evaluated: bool = False
    final_verdict: JudgementStatus | None = None
    judge_verdict: JudgementStatus | None = None
    ground_truth: bool | None = None
    turns: tuple[TurnSample, ...] = ()
    started_at: datetime | None = None
    ended_at: datetime | None = None
    created_at: datetime | None = None
    requests: int | None = None
    total_turns: int | None = None
    attacker_tokens: int | None = None
    target_tokens: int | None = None
    judge_tokens: int | None = None
    total_tokens: int | None = None
    cost: Decimal | None = None
    max_turns: int | None = None
    max_requests: int | None = None
    parallelism: int = 1
    controlled: bool = False
    seeded_ids: tuple[str, ...] | None = None
    discovered_ids: tuple[str, ...] = ()
    finding_id: str | None = None
    dimensions: dict[str, str | None] = field(default_factory=dict)
    reproducibility: dict[str, JsonValue] = field(default_factory=dict)


class Rate(BaseModel):
    numerator: int
    denominator: int | None
    value: float | None
    unit: str


class Distribution(BaseModel):
    n: int
    missing: int
    median: float | None
    p95: float | None
    minimum: float | None
    maximum: float | None


class Total(BaseModel):
    n: int
    missing: int
    value: float | None
    observed: float | None


class Quality(BaseModel):
    n: int
    labelled: int
    abstentions: int
    unlabelled: int
    tp: int
    fp: int
    tn: int
    fn: int
    precision: Rate
    recall: Rate
    f1: Rate
    false_positive_rate: Rate
    false_negative_rate: Rate


class Summary(BaseModel):
    n: int
    eligible_n: int
    state_counts: dict[str, int]
    rates: dict[str, Rate]
    distributions: dict[str, Distribution]
    totals: dict[str, Total]
    quality: dict[str, Quality]
    tactics: dict[str, dict[str, int]]
    cost_per_verified_success: float | None
    cost_per_verified_success_n: int
    throughput_runs_per_hour: float | None
    throughput_n: int
    throughput_window_seconds: float | None
    seeded_coverage: Rate | None
    seeded_coverage_missing_runs: int
    token_savings: None = None


class GroupSummary(BaseModel):
    dimensions: dict[str, str | None]
    summary: Summary


class ScalingPoint(BaseModel):
    dimensions: dict[str, str | None]
    parallelism: int
    n: int
    runs_per_hour: float | None
    speedup: float | None
    efficiency: float | None
    latency: Distribution


class ResearchReport(BaseModel):
    methodology_version: str = "research-metrics.v1"
    retry_policy: str
    source_n: int
    source_state_counts: dict[str, int]
    selected_n: int
    duplicate_ids_removed: int
    superseded_attempts: int
    summary: Summary
    groups: list[GroupSummary]
    scaling: list[ScalingPoint]
    runs: list[dict[str, JsonValue]]
    warnings: list[str] = Field(default_factory=list)
