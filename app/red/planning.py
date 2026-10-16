from app.red.compaction import CompactedMemory
from app.red.contracts import AttackPlan, TransitionReason
from app.red.skills import default_skill_library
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
            str(item.get("attacker", "")) for item in memory.recent_turns if item.get("attacker")
        )
        rationale = self._rationale(reason)
        skill = default_skill_library().get(tactic.tactic_id)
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
            desired_target_behavior=context.objective,
            expected_signal=tactic.expected_signal,
            fallback_action=fallback,
            generation_guidance=tactic.generation_guidance,
            skill_name=skill.name if skill else None,
            skill_version=skill.version if skill else None,
            skill_sha256=skill.content_hash if skill else None,
            skill_instructions=skill.instructions if skill else "",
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
