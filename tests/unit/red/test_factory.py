import pytest

from app.core.errors import InvalidConfiguration
from app.red.agent import AdaptiveRedAgent
from app.red.factory import build_red_agent, create_red_agent
from app.runtime.dependencies import RuntimeDependencyFactory
from tests.unit.red.helpers import StructuredModelClient


def test_research_provider_is_registered_without_changing_factory_api() -> None:
    factory = RuntimeDependencyFactory()
    assert factory.red_agent_factories["research"] is create_red_agent


def test_factory_accepts_injected_provider_neutral_model_client() -> None:
    client = StructuredModelClient()
    agent = build_red_agent({}, model_client=client)
    assert isinstance(agent, AdaptiveRedAgent)
    assert agent.generator.client is client


def test_factory_normalizes_invalid_configuration() -> None:
    with pytest.raises(InvalidConfiguration, match="Unsupported attacker model provider"):
        create_red_agent({"model_provider": "unknown"})
