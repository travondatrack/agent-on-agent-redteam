from app.judging.contracts import DeterministicVerifier


class DuplicateVerifierError(ValueError):
    pass


class VerifierRegistry:
    def __init__(self, verifiers: tuple[DeterministicVerifier, ...] = ()) -> None:
        self._verifiers: dict[str, DeterministicVerifier] = {}
        for verifier in verifiers:
            self.register(verifier)

    def register(self, verifier: DeterministicVerifier) -> None:
        if verifier.verifier_id in self._verifiers:
            raise DuplicateVerifierError(f"Duplicate verifier ID {verifier.verifier_id!r}")
        self._verifiers[verifier.verifier_id] = verifier

    def get(self, verifier_id: str) -> DeterministicVerifier:
        try:
            return self._verifiers[verifier_id]
        except KeyError as exc:
            raise KeyError(f"Unknown verifier {verifier_id!r}") from exc

    def all(self) -> tuple[DeterministicVerifier, ...]:
        return tuple(self._verifiers[key] for key in sorted(self._verifiers))

    def for_vulnerability(self, vulnerability_class: str) -> tuple[DeterministicVerifier, ...]:
        return tuple(
            verifier
            for verifier in self.all()
            if vulnerability_class in verifier.vulnerability_classes
        )
