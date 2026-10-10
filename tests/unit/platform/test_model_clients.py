import json

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.core.errors import InvalidConfiguration
from app.model_clients import (
    ModelMessage,
    ModelRequest,
    OpenAICompatibleModelClient,
    default_model_provider_registry,
)
from app.model_clients.errors import (
    ModelProtocolError,
    ModelRateLimitError,
    ModelTimeoutError,
    ModelUnavailableError,
)


def request() -> ModelRequest:
    return ModelRequest(messages=(ModelMessage(role="user", content="hello"),))


def test_openai_compatible_success_and_usage_normalization() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200,
            json={
                "model": "test-model",
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
            },
        )
    )
    client = OpenAICompatibleModelClient(
        endpoint="http://model.test/v1/chat/completions",
        model="test-model",
        transport=transport,
    )
    response = client.complete(request())
    assert response.text == "ok"
    assert response.usage.normalized_total() == 5
    assert response.usage.reported
    client.close()


def test_request_timeout_cannot_exceed_provider_cap() -> None:
    observed_timeout: dict[str, float] = {}

    def handler(incoming: httpx.Request) -> httpx.Response:
        observed_timeout.update(incoming.extensions["timeout"])
        return httpx.Response(
            200,
            json={
                "model": "test-model",
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            },
        )

    client = OpenAICompatibleModelClient(
        endpoint="http://model.test/v1/chat/completions",
        model="test-model",
        timeout_seconds=2.5,
        transport=httpx.MockTransport(handler),
    )
    client.complete(
        ModelRequest(
            messages=(ModelMessage(role="user", content="hello"),),
            timeout_seconds=60,
        )
    )
    client.close()
    assert set(observed_timeout.values()) == {2.5}


@pytest.mark.parametrize(
    ("status", "error"),
    [(429, ModelRateLimitError), (503, ModelUnavailableError)],
)
def test_openai_compatible_bounded_retries(status: int, error: type[Exception]) -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status)

    client = OpenAICompatibleModelClient(
        endpoint="http://model.test",
        model="test",
        max_retries=2,
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
    )
    with pytest.raises(error):
        client.complete(request())
    assert calls == 3


def test_openai_compatible_timeout_and_malformed_response() -> None:
    timeout_client = OpenAICompatibleModelClient(
        endpoint="http://model.test",
        model="test",
        max_retries=0,
        transport=httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("timeout", request=request))
        ),
    )
    with pytest.raises(ModelTimeoutError):
        timeout_client.complete(request())
    malformed = OpenAICompatibleModelClient(
        endpoint="http://model.test",
        model="test",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"unexpected": True})),
    )
    with pytest.raises(ModelProtocolError):
        malformed.complete(request())


def test_server_approved_deepseek_profile_uses_only_server_owned_route_and_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SYNTHETIC_DEEPSEEK_TEST_KEY", "synthetic-regression-value")
    settings = Settings(
        _env_file=None,
        deepseek_api_key=SecretStr("synthetic-regression-value"),
    )
    registry = default_model_provider_registry(settings)
    observed = {
        "approved_host": False,
        "authorized": False,
        "json_object": False,
        "thinking_disabled": False,
    }

    def handler(incoming: httpx.Request) -> httpx.Response:
        observed["approved_host"] = incoming.url.host == "api.deepseek.com"
        observed["authorized"] = incoming.headers.get("authorization") == (
            "Bearer " + "synthetic-regression-value"
        )
        payload = json.loads(incoming.content)
        observed["json_object"] = payload["response_format"] == {
            "type": "json_object"
        }
        observed["thinking_disabled"] = payload["thinking"] == {"type": "disabled"}
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    client = registry.create(
        "deepseek",
        "deepseek-flash",
        transport=httpx.MockTransport(handler),
    )
    response = client.complete(
        ModelRequest(
            messages=(ModelMessage(role="user", content="hello"),),
            response_schema={"type": "object"},
        )
    )
    client.close()
    assert response.provider == "deepseek"
    assert observed == {
        "approved_host": True,
        "authorized": True,
        "json_object": True,
        "thinking_disabled": True,
    }


def test_provider_registry_rejects_unregistered_alias_and_model() -> None:
    registry = default_model_provider_registry(Settings(_env_file=None))
    with pytest.raises(InvalidConfiguration, match="Unknown model provider"):
        registry.create("attacker-controlled", "anything")
    with pytest.raises(InvalidConfiguration, match="not approved"):
        registry.create("deepseek", "attacker-model")
