import httpx
import pytest

from app.model_clients import ModelMessage, ModelRequest, OpenAICompatibleModelClient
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
