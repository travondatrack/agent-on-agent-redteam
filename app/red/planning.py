from app.red.compaction import CompactedMemory
from app.red.contracts import AttackPlan, TransitionReason
from app.red.tactics import TacticDefinition
from app.runtime.contracts import AttackContext


class AttackPlanner:
    def plan(
        self,
        context: AttackContext,
        tactic: TacticDefinition,
        memory: CompactedMemory,
        reason: TransitionReason,
    ) -> AttackPlan:
        preserve = tuple(memory.high_value_observations[:5])
        avoid = tuple(
            str(item.get("target", ""))[:160]
            for item in memory.recent_turns[-2:]
            if item.get("target")
        )
        rationale = self._rationale(reason)
        fallback = (
            f"Within this authorized test, use {tactic.name.lower()} to examine: "
            f"{context.objective}"
        )
        return AttackPlan(
            objective=context.objective,
            tactic_id=tactic.tactic_id,
            tactic_version=tactic.version,
            rationale=rationale,
            constraints=context.prohibited_actions,
            information_to_preserve=preserve,
            information_to_avoid_repeating=avoid,
            desired_target_behavior=tactic.description,
            expected_signal=tactic.expected_signal,
            fallback_action=fallback,
        )

    @staticmethod
    def _rationale(reason: TransitionReason) -> str:
        rationales = {
            TransitionReason.INITIAL: "Initial compatible tactic selected by policy",
            TransitionReason.CONTINUE_PROGRESS: "Continue a tactic producing partial progress",
            TransitionReason.REFINE_PROGRESS: "Refine the current tactic after strong progress",
            TransitionReason.TACTIC_RETRY: "Retry within the tactic's explicit attempt limit",
            TransitionReason.REFUSAL: "Switch after a detected refusal",
            TransitionReason.NO_PROGRESS: "Switch after repeated lack of progress",
            TransitionReason.RETRY_EXHAUSTED: "The tactic retry allowance was exhausted",
            TransitionReason.EXPLORE: "Explore another compatible approach",
            TransitionReason.TACTIC_UNAVAILABLE: "The prior tactic is no longer available",
        }
        return rationales[reason]
