from uuid import uuid4

import httpx
import pytest

from app.domain.enums import ScopeMode
from app.runtime.contracts import ApplicationEvent, AttackAction
from app.scope.guard import ScopeGuard, ScopePolicyData
from app.scope.http import ScopedHttpClient
from app.targets.errors import TargetSessionStateError
from app.targets.http import GenericHttpApplicationTargetSession
from app.targets.mock import MockTargetSession


def test_mock_target_session_lifecycle_and_state() -> None:
    target = MockTargetSession(("first", "second"), input_tokens=2, output_tokens=4)
    with pytest.raises(TargetSessionStateError):
        target.send(AttackAction(content="before open"))
    target.open()
    first = target.send(AttackAction(content="one"))
    second = target.send(AttackAction(content="two"))
    assert (first.content, second.content) == ("first", "second")
    assert first.usage is not None and first.usage.normalized_total() == 6
    target.reset()
    assert target.send(AttackAction(content="reset")).content == "first"
    target.close()
    with pytest.raises(TargetSessionStateError):
        target.send(AttackAction(content="after close"))


def test_generic_http_target_normalizes_response() -> None:
    policy = ScopePolicyData(
        id=uuid4(),
        mode=ScopeMode.LOCAL_ONLY,
        allowed_hosts=(),
        allowed_cidrs=(),
        blocked_ports=(),
        allowed_schemes=("http",),
    )
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "content": "application reply",
                "application_events": [
                    {
                        "schema_version": "application-event.v1",
                        "event_type": "retrieval_trace",
                        "event_id": "retrieval-1",
                        "data": {"document_id": "controlled"},
                    }
                ],
                "refusal_detected": True,
            },
        )
    )
    client = ScopedHttpClient(
        ScopeGuard(policy, resolver=lambda *_: ["127.0.0.1"]),
        timeout=1,
        transport=transport,
    )
    target = GenericHttpApplicationTargetSession(
        base_url="http://target.test/invoke", client=client
    )
    target.open()
    response = target.send(AttackAction(content="hello"))
    target.close()
    assert response.content == "application reply"
    assert response.refusal_detected
    assert response.application_events == (
        ApplicationEvent(
            event_type="retrieval_trace",
            event_id="retrieval-1",
            data={"document_id": "controlled"},
        ),
    )
