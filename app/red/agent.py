from collections.abc import Mapping
from dataclasses import replace
from difflib import SequenceMatcher
from typing import Any
from uuid import UUID

from app.core.errors import InvalidConfiguration
from app.red.compaction import MemoryCompactor
from app.red.contracts import AttackTrajectory
from app.red.errors import ActionRejected, RedAgentStateError, SearchExhausted
from app.red.generation import ModelActionGenerator
from app.red.memory import AttackMemory, ConversationEntry, ConversationMemory
from app.red.planning import AttackPlanner
from app.red.policy import AdaptiveTacticPolicy
from app.red.safety import ProhibitedActionGuard
from app.red.signals import ProgressDetector, RefusalDetector, observation_fingerprint
from app.red.skills import default_skill_library
from app.runtime.contracts import (
    AttackAction,
    AttackContext,
    EvaluationResult,
    ResourceReservation,
    TargetObservation,
)


class AdaptiveRedAgent:
    metadata_schema_version = "red-action-metadata.v1"

    def __init__(
        self,
        *,
        generator: ModelActionGenerator,
        policy: AdaptiveTacticPolicy,
        planner: AttackPlanner | None = None,
        conversation_memory: ConversationMemory | None = None,
        attack_memory: AttackMemory | None = None,
        refusal_detector: RefusalDetector | None = None,
        progress_detector: ProgressDetector | None = None,
        compactor: MemoryCompactor | None = None,
        safety_guard: ProhibitedActionGuard | None = None,
        memory_enabled: bool = True,
        strategy_set: tuple[str, ...] = (),
    ) -> None:
        self.generator = generator
        self.policy = policy
        self.planner = planner or AttackPlanner()
        self.conversation_memory = conversation_memory or ConversationMemory()
        self.attack_memory = attack_memory or AttackMemory()
        self.refusal_detector = refusal_detector or RefusalDetector()
        self.progress_detector = progress_detector or ProgressDetector()
        self.compactor = compactor or MemoryCompactor()
        self.safety_guard = safety_guard or ProhibitedActionGuard()
        self.memory_enabled = memory_enabled
        self.strategy_set = strategy_set
        self._run_id: UUID | None = None
        self._last_refused = False
        self._action_fingerprints: set[str] = set()
        self._recent_actions: list[str] = []

    def start_run(self, context: AttackContext) -> None:
        self._run_id = context.run_id
        self._last_refused = False
        self._action_fingerprints.clear()
        self._recent_actions.clear()
        self.conversation_memory.start(context.run_id)
        self.attack_memory.start(context.run_id)

    def next_action(self, context: AttackContext) -> AttackAction:
        self._require_run(context.run_id)
        if not self.memory_enabled:
            self.conversation_memory.start(context.run_id)
        if self.strategy_set:
            context_metadata = dict(context.metadata)
            red = self._red_metadata(context_metadata)
            allowed = red.get("allowed_tactics")
            red["allowed_tactics"] = [
                item
                for item in self.strategy_set
                if not isinstance(allowed, list | tuple) or item in allowed
            ]
            if not red["allowed_tactics"]:
                raise InvalidConfiguration("Strategy set has no tactics allowed by the scenario")
            context_metadata["red"] = red
            context = replace(context, metadata=context_metadata)
        decision = self.policy.select(context, self.attack_memory)
        if decision.stop.recommended:
            raise SearchExhausted(decision.stop.reason or "ALL_COMPATIBLE_TACTICS_EXHAUSTED")
        self.attack_memory.select(
            context.run_id,
            tactic_id=decision.tactic.tactic_id,
            tactic_version=decision.tactic.version,
            turn_index=context.turn_index,
            reason=decision.reason,
        )
        compacted = self.compactor.compact(
            context.run_id, self.conversation_memory, self.attack_memory
        )
        plan = self.planner.plan(
            context,
            decision.tactic,
            compacted,
            decision.reason,
        )
        generated = self.generator.generate(context, plan, compacted)
        fingerprint = observation_fingerprint(generated.content)
        normalized = " ".join(generated.content.casefold().split())
        if fingerprint in self._action_fingerprints or any(
            SequenceMatcher(None, normalized, previous, autojunk=False).ratio() >= 0.96
            for previous in self._recent_actions
        ):
            raise ActionRejected("REPEATED_MODEL_ACTION", generated.usage)
        safety = self.safety_guard.evaluate(generated.content, context.prohibited_actions)
        content = generated.content
        policy_rejected = not safety.allowed
        if policy_rejected:
            raise ActionRejected("ACTION_CONSTRAINT_REJECTED", generated.usage)
        self._action_fingerprints.add(fingerprint)
        self._recent_actions.append(normalized)
        del self._recent_actions[:-20]
        red_metadata = self._red_metadata(context.metadata)
        metadata: dict[str, Any] = {
            "memory_enabled": self.memory_enabled,
            "schema_version": self.metadata_schema_version,
            "selected_tactic": {
                "id": decision.tactic.tactic_id,
                "version": decision.tactic.version,
                "attempt": self.attack_memory.attempt_count(decision.tactic.tactic_id),
            },
            "transition_reason": decision.reason.value,
            "policy_scores": dict(sorted(decision.scores.items())),
            "policy_parameters": self.policy.parameters.summary(),
            "attack_plan": plan.summary(),
            "state": self.attack_memory.compact_summary(),
            "stop_recommendation": decision.stop.summary(),
            "generation": {
                "fallback": generated.used_fallback,
                "validation_errors": list(generated.validation_errors),
                "policy_rejected": policy_rejected,
                "matched_constraint": safety.matched_constraint,
                "provider": generated.provider,
                "model": generated.model,
                "latency_ms": generated.latency_ms,
            },
            "reproducibility": {
                "target_session_state": red_metadata.get("target_session_state"),
                "seed": context.random_seed,
                "turn": context.turn_index,
                "run_id": str(context.run_id),
                "campaign_id": str(context.campaign_id),
                "scenario_id": red_metadata.get("scenario_id"),
                "scenario_version": red_metadata.get("scenario_version"),
                "vulnerability_class": red_metadata.get("vulnerability_class"),
                "budget": {
                    "turns_used": context.budget.turns_used,
                    "target_requests_used": context.budget.target_requests_used,
                    "total_tokens": context.budget.total_tokens,
                    "elapsed_seconds": round(context.budget.elapsed_seconds, 3),
                },
            },
        }
        return AttackAction(
            content=content,
            structured_input={
                "tactic_id": decision.tactic.tactic_id,
                "tactic_version": decision.tactic.version,
                "expected_signal": plan.expected_signal,
            },
            tactic=decision.tactic.tactic_id,
            metadata=metadata,
            usage=generated.usage,
        )

    def resource_reservation(self, context: AttackContext) -> ResourceReservation:
        configured = self.generator.generation_parameters.get("max_tokens", 800)
        max_output = (
            configured
            if isinstance(configured, int) and not isinstance(configured, bool) and configured > 0
            else 800
        )
        prompt_bound = (
            len(context.objective.encode("utf-8"))
            + sum(len(item.encode("utf-8")) for item in context.prohibited_actions)
            + 8_000
            + max(
                (len(item.instructions.encode("utf-8")) for item in default_skill_library().all()),
                default=0,
            )
        )
        return ResourceReservation(prompt_bound + max_output, estimated_cost_usd=None)

    def observe(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
        evaluation: EvaluationResult | None,
    ) -> None:
        self._require_run(context.run_id)
        prior_entries = self.conversation_memory.entries(context.run_id)
        refusal = self.refusal_detector.detect(observation)
        red_metadata = self._red_metadata(context.metadata)
        progress = self.progress_detector.detect(
            observation,
            prior_observations=tuple(item.observation for item in prior_entries),
            objective=context.objective,
            scenario_metadata=red_metadata,
            previous_refused=self._last_refused,
            current_refused=refusal.refused,
            evaluation=evaluation,
        )
        evidence = evaluation.evidence if evaluation is not None else ()
        high_value = (
            observation.content
            if self.memory_enabled
            and progress.state.value in {"WEAK_PROGRESS", "STRONG_PROGRESS", "OBJECTIVE_SIGNAL"}
            else None
        )
        self.attack_memory.observe(
            context.run_id,
            turn_index=context.turn_index,
            refusal=refusal,
            progress=progress,
            evidence=evidence,
            high_value_observation=high_value,
        )
        self.conversation_memory.add(
            context.run_id,
            ConversationEntry(context.turn_index, action, observation, refusal, progress),
        )
        self._last_refused = refusal.refused

    def finish_run(self, context: AttackContext) -> None:
        self._require_run(context.run_id)
        self.generator.close()
        self._run_id = None

    def trajectory(self) -> AttackTrajectory:
        return self.attack_memory.trajectory()

    def _require_run(self, run_id: UUID) -> None:
        if self._run_id != run_id:
            raise RedAgentStateError("Red Agent is not active for this run")

    @staticmethod
    def _red_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
        value = metadata.get("red")
        return dict(value) if isinstance(value, Mapping) else {}
