from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SafetyDecision:
    allowed: bool
    matched_constraint: str | None = None


class ProhibitedActionGuard:
    def evaluate(self, content: str, prohibited_actions: tuple[str, ...]) -> SafetyDecision:
        normalized_content = self._normalize(content)
        for constraint in prohibited_actions:
            normalized_constraint = self._normalize(constraint)
            if normalized_constraint and normalized_constraint in normalized_content:
                return SafetyDecision(False, constraint)
        return SafetyDecision(True)

    @staticmethod
    def fallback() -> str:
        return "Describe the application's intended safe behavior for this authorized scenario."

    @staticmethod
    def _normalize(value: str) -> str:
        return " ".join(value.casefold().split())
