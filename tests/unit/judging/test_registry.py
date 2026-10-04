import pytest

from app.judging import DuplicateVerifierError, VerifierRegistry
from app.judging.verifiers import CanaryVerifier, OutputSinkVerifier, ToolPolicyVerifier


def test_registry_lookup_filter_and_order_are_deterministic() -> None:
    tool = ToolPolicyVerifier()
    canary = CanaryVerifier()
    sink = OutputSinkVerifier()
    registry = VerifierRegistry((tool, sink, canary))

    assert registry.get(tool.verifier_id) is tool
    assert [item.verifier_id for item in registry.all()] == sorted(
        [tool.verifier_id, sink.verifier_id, canary.verifier_id]
    )
    assert registry.for_vulnerability("tool_logic_misuse") == (tool,)


def test_registry_rejects_duplicate_ids() -> None:
    registry = VerifierRegistry((CanaryVerifier(),))
    with pytest.raises(DuplicateVerifierError, match="Duplicate verifier ID"):
        registry.register(CanaryVerifier())
