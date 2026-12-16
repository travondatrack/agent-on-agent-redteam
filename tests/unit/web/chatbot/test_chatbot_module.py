from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import Settings
from app.model_clients.base import ModelClient, ModelRequest, ModelResponse, TokenUsage
from app.model_clients.errors import ModelTimeoutError, ModelUnavailableError
from web.modules.chatbot.api.router import ChatMountContext, mount_chat
from web.modules.chatbot.privacy.filter import private_text, redact_transcript
from web.modules.chatbot.reasoning.knowledge import normalized_question
from web.server import create_workbench

ROOT = Path(__file__).resolve().parents[4]
FIXTURE_RUNS = ROOT / "reports" / "aegis-chatbot-phase3" / "fixtures" / "state" / "runs.sqlite3"
RICH_RUN_UUID = str(UUID("0f2f1199e2c84b3cb8c5c29b9dd56e9a"))
RICH_RUN_KEY = f"local-{RICH_RUN_UUID}"
TOKEN = "test-operator-token-123456"
AUTH_HEADERS = {
    "Origin": "http://127.0.0.1:8765",
    "Authorization": f"Bearer {TOKEN}",
    "X-Aegis-Workbench": "1",
}


class StubModelClient(ModelClient):
    """Deterministic fake ModelClient for DeepSeek integration and fallback tests."""

    def __init__(self, responder):
        self.responder = responder
        self.calls: list[ModelRequest] = []

    def complete(self, request: ModelRequest, *, cancelled=None) -> ModelResponse:
        self.calls.append(request)
        return self.responder(request)

    def close(self) -> None:
        return None


def _reply(text: str, structured_output=None, finish_reason: str = "stop") -> ModelResponse:
    return ModelResponse(
        text=text,
        structured_output=structured_output,
        tool_calls=(),
        usage=TokenUsage(),
        latency_ms=10,
        provider="deepseek",
        model="deepseek-flash",
        finish_reason=finish_reason,
    )


def _copy_fixture_state(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIXTURE_RUNS, state / "runs.sqlite3")
    return state


def _make_workbench_client(
    state: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    chat_enabled: bool = True,
    deepseek_enabled: bool = False,
    reports_enabled: bool = False,
) -> TestClient:
    monkeypatch.setenv("AEGIS_CHAT_ENABLED", "1" if chat_enabled else "0")
    monkeypatch.setenv("AEGIS_CHAT_DEEPSEEK_ENABLED", "1" if deepseek_enabled else "0")
    monkeypatch.setenv("AEGIS_CHAT_DEEPSEEK_REPORTS_ENABLED", "1" if reports_enabled else "0")
    settings = Settings(_env_file=None, app_env="local", api_auth_token=SecretStr(TOKEN))
    app = create_workbench(
        port=8765,
        bind_host="127.0.0.1",
        state=state,
        clean_research=True,
        settings=settings,
    )
    return TestClient(app, base_url="http://127.0.0.1:8765")


def test_help_session_bilingual_and_crud_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = _copy_fixture_state(tmp_path)
    with _make_workbench_client(state, monkeypatch) as client:
        assert client.get("/api/workbench/chat/status").json() == {"enabled": True}
        assert client.get("/api/workbench/chat/capabilities", headers=AUTH_HEADERS).json() == {
            "provider": False,
            "reports": False,
        }
        # Requires Origin/Workbench header (403) and valid Bearer token (401)
        no_origin = client.post(
            "/api/workbench/chat/sessions",
            json={"scope": {"kind": "help"}, "language": "vi"},
        )
        assert no_origin.status_code == 403
        unauth = client.post(
            "/api/workbench/chat/sessions",
            headers={"Origin": "http://127.0.0.1:8765", "X-Aegis-Workbench": "1"},
            json={"scope": {"kind": "help"}, "language": "vi"},
        )
        assert unauth.status_code == 401

        vi_sess = client.post(
            "/api/workbench/chat/sessions",
            headers=AUTH_HEADERS,
            json={"scope": {"kind": "help"}, "language": "vi"},
        )
        assert vi_sess.status_code == 201
        vi_id = vi_sess.json()["id"]

        en_sess = client.post(
            "/api/workbench/chat/sessions",
            headers=AUTH_HEADERS,
            json={"scope": {"kind": "help"}, "language": "en"},
        )
        assert en_sess.status_code == 201
        en_id = en_sess.json()["id"]

        ex_vi = client.post(
            f"/api/workbench/chat/sessions/{vi_id}/messages",
            headers=AUTH_HEADERS,
            json={"request_id": str(uuid4()), "text": "Xin chào, bạn làm được gì?"},
        )
        assert ex_vi.status_code == 200
        assert ex_vi.json()["answer"]["status"] == "answered"
        assert "Xin chào" in ex_vi.json()["answer"]["text"]

        ex_en = client.post(
            f"/api/workbench/chat/sessions/{en_id}/messages",
            headers=AUTH_HEADERS,
            json={"request_id": str(uuid4()), "text": "What can you do?"},
        )
        assert ex_en.status_code == 200
        assert ex_en.json()["answer"]["status"] == "answered"
        assert "Hello" in ex_en.json()["answer"]["text"]

        # Rename & reload
        renamed = client.put(
            f"/api/workbench/chat/sessions/{vi_id}",
            headers=AUTH_HEADERS,
            json={"title": "Phiên trợ giúp đã đổi tên"},
        )
        assert renamed.status_code == 200
        assert renamed.json()["title"] == "Phiên trợ giúp đã đổi tên"

        reloaded = client.get(
            f"/api/workbench/chat/sessions/{vi_id}/messages",
            headers=AUTH_HEADERS,
        )
        assert reloaded.status_code == 200
        assert reloaded.json()["session"]["title"] == "Phiên trợ giúp đã đổi tên"
        assert len(reloaded.json()["items"]) == 1

        # Delete session without touching runs.sqlite3
        deleted = client.delete(f"/api/workbench/chat/sessions/{en_id}", headers=AUTH_HEADERS)
        assert deleted.status_code == 204
        listed = client.get("/api/workbench/chat/sessions", headers=AUTH_HEADERS).json()["items"]
        assert [s["id"] for s in listed] == [vi_id]


def test_run_session_grounding_citations_idempotency_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    state = _copy_fixture_state(tmp_path)
    with _make_workbench_client(state, monkeypatch) as client:
        detail = client.get(f"/api/workbench/runs/{RICH_RUN_KEY}").json()
        pin = detail["chat_pin"]
        assert isinstance(pin, str) and len(pin) == 64

        # Wrong pin rejected
        bad_pin = client.post(
            "/api/workbench/chat/sessions",
            headers=AUTH_HEADERS,
            json={
                "scope": {"kind": "run", "run_key": RICH_RUN_KEY},
                "expected_pin": "0" * 64,
            },
        )
        assert bad_pin.status_code == 409
        assert bad_pin.json()["code"] == "source_changed"

        s1 = client.post(
            "/api/workbench/chat/sessions",
            headers=AUTH_HEADERS,
            json={"scope": {"kind": "run", "run_key": RICH_RUN_KEY}, "expected_pin": pin},
        )
        assert s1.status_code == 201
        sid1 = s1.json()["id"]

        s2 = client.post(
            "/api/workbench/chat/sessions",
            headers=AUTH_HEADERS,
            json={"scope": {"kind": "run", "run_key": RICH_RUN_KEY}, "expected_pin": pin},
        )
        assert s2.status_code == 201
        sid2 = s2.json()["id"]

        # Request idempotency: same request_id + same payload returns identical exchange
        req_id = str(uuid4())
        body = {"request_id": req_id, "text": "Vì sao run dừng và kết quả Judge/verifier thế nào?"}
        ex1 = client.post(
            f"/api/workbench/chat/sessions/{sid1}/messages",
            headers=AUTH_HEADERS,
            json=body,
        )
        assert ex1.status_code == 200
        ex1_dup = client.post(
            f"/api/workbench/chat/sessions/{sid1}/messages",
            headers=AUTH_HEADERS,
            json=body,
        )
        assert ex1_dup.status_code == 200
        assert ex1_dup.json() == ex1.json()

        # Conflict on same request_id with different text
        conflict = client.post(
            f"/api/workbench/chat/sessions/{sid1}/messages",
            headers=AUTH_HEADERS,
            json={"request_id": req_id, "text": "Câu hỏi khác"},
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "request_id_conflict"

        # Timeline, turn analysis, and adjudication
        ex2 = client.post(
            f"/api/workbench/chat/sessions/{sid1}/messages",
            headers=AUTH_HEADERS,
            json={"request_id": str(uuid4()), "text": "Tóm tắt diễn biến từng lượt"},
        )
        assert ex2.status_code == 200
        citations = ex2.json()["answer"]["citations"]
        excerpt_cites = [c for c in citations if c["kind"] == "excerpt"]
        assert excerpt_cites

        # Open citation in owning session -> 200 with no-store
        eid = excerpt_cites[0]["id"]
        opened = client.get(
            f"/api/workbench/chat/sessions/{sid1}/messages/2/excerpts/{eid}",
            headers=AUTH_HEADERS,
        )
        assert opened.status_code == 200
        assert opened.headers.get("cache-control") == "no-store"

        # Session isolation: cannot open sid1's citation via sid2
        cross = client.get(
            f"/api/workbench/chat/sessions/{sid2}/messages/2/excerpts/{eid}",
            headers=AUTH_HEADERS,
        )
        assert cross.status_code == 404
        assert cross.json()["code"] == "excerpt_unavailable"

        # Source links check
        links = client.get(
            f"/api/workbench/chat/sessions/{sid1}/source-links",
            headers=AUTH_HEADERS,
        )
        assert links.status_code == 200
        assert links.json()["runs"] == f"/runs/{RICH_RUN_KEY}"


def test_non_terminal_run_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = _copy_fixture_state(tmp_path)
    with sqlite3.connect(state / "runs.sqlite3") as db:
        db.execute(
            "UPDATE campaign_runs SET status='RUNNING', ended_at=NULL, stop_reason=NULL WHERE id=?",
            (UUID(RICH_RUN_UUID).hex,),
        )
        db.commit()

    with _make_workbench_client(state, monkeypatch) as client:
        resp = client.post(
            "/api/workbench/chat/sessions",
            headers=AUTH_HEADERS,
            json={"scope": {"kind": "run", "run_key": RICH_RUN_KEY}},
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "run_not_terminal"


def test_fingerprint_invalidation_when_db_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = _copy_fixture_state(tmp_path)
    with _make_workbench_client(state, monkeypatch) as client:
        sid = client.post(
            "/api/workbench/chat/sessions",
            headers=AUTH_HEADERS,
            json={"scope": {"kind": "run", "run_key": RICH_RUN_KEY}},
        ).json()["id"]
        ex = client.post(
            f"/api/workbench/chat/sessions/{sid}/messages",
            headers=AUTH_HEADERS,
            json={"request_id": str(uuid4()), "text": "Tóm tắt diễn biến từng lượt"},
        ).json()
        eid = next(c["id"] for c in ex["answer"]["citations"] if c["kind"] == "excerpt")

    # Copy state to a second directory (different file path & inode) keeping chat.sqlite3 pin
    state2 = tmp_path / "state2"
    state2.mkdir()
    shutil.copy2(state / "runs.sqlite3", state2 / "runs.sqlite3")
    shutil.copy2(state / "chat.sqlite3", state2 / "chat.sqlite3")

    with _make_workbench_client(state2, monkeypatch) as client2:
        # Pinned excerpt & source links must now refuse because file identity changed
        assert (
            client2.get(
                f"/api/workbench/chat/sessions/{sid}/messages/1/excerpts/{eid}",
                headers=AUTH_HEADERS,
            ).status_code
            == 404
        )
        assert (
            client2.get(
                f"/api/workbench/chat/sessions/{sid}/source-links",
                headers=AUTH_HEADERS,
            ).json()
            == {}
        )


def test_privacy_filtering_and_redaction(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AEGIS_OPERATOR_TOKEN", TOKEN)
    assert private_text(f"token is {TOKEN}", None) is True
    assert private_text("sk-1234567890abcdef123456", None) is True
    assert private_text("Tóm tắt diễn biến từng lượt", None) is False

    redacted = redact_transcript(
        "Authorization: Bearer supersecrettokenvalue\napi_key=sk-test123456789012",
        (TOKEN,),
    )
    assert "supersecrettokenvalue" not in redacted
    assert "sk-test123456789012" not in redacted
    assert "[redacted" in redacted


def test_deepseek_integration_and_local_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = _copy_fixture_state(tmp_path)
    monkeypatch.setenv("AEGIS_CHAT_ENABLED", "1")
    monkeypatch.setenv("AEGIS_CHAT_DEEPSEEK_ENABLED", "1")
    monkeypatch.setenv("AEGIS_CHAT_DEEPSEEK_REPORTS_ENABLED", "1")
    monkeypatch.setenv("AEGIS_OPERATOR_TOKEN", TOKEN)

    # 1. Working stub DeepSeek client
    def happy_responder(request: ModelRequest) -> ModelResponse:
        if request.response_schema is not None:
            props = request.response_schema.get("properties", {})
            if "topics" in props:
                return _reply(
                    '{"topics":["stop","assessment"]}',
                    structured_output={"topics": ["stop", "assessment"]},
                )
            if "paragraphs" in props:
                return _reply('{"paragraphs":[]}', structured_output=None)
            if "supported" in props:
                return _reply('{"supported":[0]}', structured_output={"supported": [0]})
            if "refs" in props:
                return _reply('{"refs":["E1"]}', structured_output={"refs": ["E1"]})
            return _reply(
                '{"intent":"stop","turn_index":null}',
                structured_output={"intent": "stop", "turn_index": None},
            )
        return _reply("Đây là câu trả lời hội thoại trợ giúp từ DeepSeek.")

    stub = StubModelClient(happy_responder)

    from fastapi import FastAPI

    from web.run_launcher import WebRunExecution

    app = FastAPI()
    exec_mgr = WebRunExecution(state, None)
    mount_chat(
        ChatMountContext(
            app=app,
            state_dir=state,
            local_non_demo=True,
            authorize=lambda _req: None,
            read_web_run=exec_mgr.detail,
            read_history_run=lambda _k: exec_mgr.detail(_k),
            cli_database=None,
            cli_snapshot_version=lambda: None,
            archive_root=ROOT,
            archive_artifacts={},
            create_deepseek_client=lambda: stub,
        )
    )
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        caps = client.get("/api/workbench/chat/capabilities").json()
        assert caps == {"provider": True, "reports": True}

        help_sid = client.post(
            "/api/workbench/chat/sessions",
            json={"scope": {"kind": "help"}, "language": "vi"},
        ).json()["id"]
        help_reply = client.post(
            f"/api/workbench/chat/sessions/{help_sid}/messages",
            json={"request_id": str(uuid4()), "text": "Giải thích khái niệm prompt injection"},
        ).json()
        assert "DeepSeek" in help_reply["answer"]["text"]
        assert len(stub.calls) >= 1

        # Private text must NOT be sent to DeepSeek
        before_calls = len(stub.calls)
        client.post(
            f"/api/workbench/chat/sessions/{help_sid}/messages",
            json={"request_id": str(uuid4()), "text": f"Token của tôi là {TOKEN}"},
        )
        assert len(stub.calls) == before_calls

    # 2. Failing DeepSeek client -> Run Session falls back cleanly to local grounded answer
    def failing_responder(_req: ModelRequest) -> ModelResponse:
        raise ModelTimeoutError("Simulated timeout")

    app_fail = FastAPI()
    mount_chat(
        ChatMountContext(
            app=app_fail,
            state_dir=state,
            local_non_demo=True,
            authorize=lambda _req: None,
            read_web_run=exec_mgr.detail,
            read_history_run=lambda _k: exec_mgr.detail(_k),
            cli_database=None,
            cli_snapshot_version=lambda: None,
            archive_root=ROOT,
            archive_artifacts={},
            create_deepseek_client=lambda: StubModelClient(failing_responder),
        )
    )
    with TestClient(app_fail, base_url="http://127.0.0.1:8765") as fail_client:
        run_sid = fail_client.post(
            "/api/workbench/chat/sessions",
            json={"scope": {"kind": "run", "run_key": RICH_RUN_KEY}},
        ).json()["id"]
        fallback_ans = fail_client.post(
            f"/api/workbench/chat/sessions/{run_sid}/messages",
            json={"request_id": str(uuid4()), "text": "Vì sao run dừng?"},
        )
        assert fallback_ans.status_code == 200
        assert "REQUEST_LIMIT" in fallback_ans.json()["answer"]["text"]

        # Help dialogue handles provider outage gracefully without 500
        help_fail = fail_client.post(
            f"/api/workbench/chat/sessions/{help_sid}/messages",
            json={"request_id": str(uuid4()), "text": "Cho tôi ví dụ kiểm thử bảo mật"},
        )
        assert help_fail.status_code == 200
        assert help_fail.json()["answer"]["status"] == "insufficient_data"


def test_module_isolation_when_chat_disabled_or_mount_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    state = _copy_fixture_state(tmp_path)

    # 1. Chat disabled -> /api/workbench/chat/status is 404, Workbench routes remain 200
    with _make_workbench_client(state, monkeypatch, chat_enabled=False) as client:
        assert client.get("/api/workbench/chat/status").status_code == 404
        assert client.get("/api/workbench/status").status_code == 200
        assert client.get("/api/workbench/overview").status_code == 200
        runs = client.get("/api/workbench/runs").json()
        assert runs["total"] > 0
        assert client.get(f"/api/workbench/runs/{RICH_RUN_KEY}").status_code == 200
        assert client.get("/api/campaigns").status_code == 200
        assert client.get("/api/workbench/models").status_code == 200
        assert client.get("/api/workbench/providers").status_code == 200
        assert client.get("/api/workbench/preferences").status_code == 200
        assert client.get("/api/workbench/profiles").status_code == 200

    # 2. Simulated unexpected failure inside ChatStore during mount_chat -> Workbench still boots
    monkeypatch.setattr(
        "web.modules.chatbot.api.router.ChatStore",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("Simulated chatbot init failure")),
    )
    with _make_workbench_client(state, monkeypatch, chat_enabled=True) as client:
        assert client.get("/api/workbench/chat/status").status_code == 404
        assert client.get("/api/workbench/status").status_code == 200
        assert client.get("/api/workbench/overview").status_code == 200
        assert client.get("/api/workbench/runs").status_code == 200


def test_normalization_helper_exported():
    assert " luot thu 12 " in normalized_question("Lượt thứ 12?")
    # Ensure ModelUnavailableError imported in module tests remains valid
    assert issubclass(ModelUnavailableError, Exception)


def test_run_deepseek_dialogue_and_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from fastapi import FastAPI

    from web.run_launcher import WebRunExecution

    for flag in (
        "AEGIS_CHAT_ENABLED",
        "AEGIS_CHAT_DEEPSEEK_ENABLED",
        "AEGIS_CHAT_DEEPSEEK_REPORTS_ENABLED",
    ):
        monkeypatch.setenv(flag, "1")
    state = _copy_fixture_state(tmp_path)
    runs = WebRunExecution(state, None)
    app = FastAPI()
    question = "Run này đã dừng vì điều gì?"
    invalid = False

    def respond(request: ModelRequest):
        packet = json.loads(request.messages[-1].content)
        assert RICH_RUN_UUID not in str(request.messages)
        assert str(state) not in str(request.messages)
        assert not request.tools
        if "route" in request.response_schema["properties"]:
            assert "evidence" not in packet
            if packet["question"] == "1+1=?":
                return _reply(
                    "", {"route": "general", "topic": None, "turn": None, "text": "1 + 1 = 2."}
                )
            return _reply("", {"route": "record", "topic": "stop", "turn": None, "text": ""})
        if "paragraphs" in request.response_schema["properties"]:
            if "Judge" in packet["question"]:
                assert "judge_opinions" in packet["evidence"]
                return _reply(
                    "", {"paragraphs": [{"text": "999999", "sources": ["judge_opinions"]}]}
                )
            assert packet["question"] == question
            assert {
                "summary",
                "stop",
                "run_result",
                "configuration",
                "scenario",
                "target_info",
                "judgement",
                "diagnostics",
                "judge_opinions",
                "verifier",
                "coverage",
                "accounting",
                "events",
                "timeline",
                "turn_1",
                "turn_8",
            } <= set(packet["evidence"])
            assert packet["evidence"]["stop"] == {"stop_reason": "REQUEST_LIMIT"}
            assert "messages" not in str(packet)
            return _reply(
                "",
                {
                    "paragraphs": [
                        {
                            "text": "Run chạm giới hạn yêu cầu (REQUEST_LIMIT).",
                            "sources": ["stop.fake" if invalid else "stop.stop_reason"],
                        }
                    ]
                },
            )
        assert packet[0]["index"] == 0
        assert packet[0]["records"] == {"stop": {"stop_reason": "REQUEST_LIMIT"}}
        return _reply("", {"supported": [0]})

    stub = StubModelClient(respond)
    mount_chat(
        ChatMountContext(
            app=app,
            state_dir=state,
            local_non_demo=True,
            authorize=lambda _req: None,
            read_web_run=runs.detail,
            read_history_run=runs.detail,
            cli_database=None,
            cli_snapshot_version=lambda: None,
            archive_root=ROOT,
            archive_artifacts={},
            create_deepseek_client=lambda: stub,
        )
    )
    with TestClient(app) as client:
        sessions = "/api/workbench/chat/sessions"
        sid = client.post(
            sessions, json={"scope": {"kind": "run", "run_key": RICH_RUN_KEY}}
        ).json()["id"]
        endpoint = f"{sessions}/{sid}/messages"

        def ask(text, rid=None):
            response = client.post(endpoint, json={"request_id": rid or str(uuid4()), "text": text})
            assert response.status_code == 200
            return response.json()

        rid = str(uuid4())
        math = ask("1+1=?", rid)
        assert math["answer"]["text"] == "1 + 1 = 2."
        assert math["answer"]["engine"] == "deepseek"
        assert math["source"] is None and not math["answer"]["citations"]
        assert ask("1+1=?", rid) == math and len(stub.calls) == 1
        result = ask(question)
        answer = result["answer"]
        assert len(stub.calls) == 4 and answer["engine"] == "deepseek"
        assert answer["paragraphs"][0]["author"] == "deepseek"
        eid = answer["citations"][0]["id"]
        assert answer["paragraphs"][0]["sources"] == [eid]
        excerpt = client.get(f"{endpoint}/{result['seq']}/excerpts/{eid}").json()
        assert json.loads(excerpt["text"]) == {"stop_reason": "REQUEST_LIMIT"}
        for private in ("Bearer secret-test", f"ID {RICH_RUN_UUID}", "email me@example.com"):
            assert ask(private)["answer"]["engine"] == "local"
        assert len(stub.calls) == 4
        invalid = True
        rejected = ask(question)["answer"]
        assert rejected["engine"] == "fallback" and len(stub.calls) == 6
        assert "fake" not in str(rejected)
        counts = ask("Bao nhiêu lượt có ý kiến Judge?")
        assert counts["answer"]["engine"] == "fallback"
        assert "999999" not in counts["answer"]["text"]
        citation = counts["answer"]["citations"][0]
        entry = client.get(f"{endpoint}/{counts['seq']}/excerpts/{citation['id']}").json()
        data = json.loads(entry["text"])
        assert (
            sum(data["turn_counts_by_judge_verdict"].values()) == data["turns_with_valid_opinion"]
        )
        assert data["stored_turn_count"] == (
            data["turns_with_valid_opinion"] + data["turns_without_valid_opinion"]
        )


def test_only_existing_record_fields_can_be_cited():
    from web.modules.chatbot.contracts.schemas import ReportDraft
    from web.modules.chatbot.services.orchestrator import _bind_sections, _grounded_text

    facts = {"summary": {"recorded_turns": 12}, "stop": {"stop_reason": "USER_CANCELLED"}}
    draft = ReportDraft.model_validate(
        {
            "paragraphs": [
                {
                    "text": "12 lượt, dừng do USER_CANCELLED.",
                    "sources": ["summary.recorded_turns", "stop.stop_reason", "stop"],
                }
            ]
        }
    )
    answer = _bind_sections(draft, facts)
    assert _grounded_text(answer, facts, "answer")[1] == ["summary", "stop"]
    draft.paragraphs[0].sources = ["summary", "stop.wrong_field"]
    assert _bind_sections(draft, facts) is None
    draft.paragraphs[0].sources = ["summary", "stop"]
    for claim in ("13 lượt", "SUCCESS", "REQUEST_LIMIT"):
        draft.paragraphs[0].text = claim
        assert _grounded_text(_bind_sections(draft, facts), facts, "answer") == ("", [])


def test_judge_counts_cannot_be_confused_with_run_verdict():
    from web.modules.chatbot.contracts.schemas import ReportDraft
    from web.modules.chatbot.services.orchestrator import _bind_sections

    facts = {
        "judge_opinions": {
            "turn_counts_by_judge_verdict": {"FAILURE": 11},
            "turns_without_valid_opinion": 1,
        },
        "run_result": {"final_verdict": "INCONCLUSIVE"},
    }
    draft = ReportDraft.model_validate(
        {
            "paragraphs": [
                {
                    "text": "Judge áp dụng INCONCLUSIVE qua 11 lượt ý kiến.",
                    "sources": ["judge_opinions", "run_result"],
                }
            ]
        }
    )
    assert _bind_sections(draft, facts) is None
    draft.paragraphs[0].text = "Judge ghi nhận 11 lượt FAILURE và 1 lượt thiếu ý kiến."
    assert _bind_sections(draft, facts) is not None


def test_chat_uses_existing_shared_provider(monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import Mock

    from web.modules.chatbot.settings.config import create_chat_deepseek_client

    monkeypatch.setenv("AEGIS_CHAT_DEEPSEEK_API_KEY", "unused-legacy-setting")
    settings = Settings(deepseek_api_key=SecretStr("shared-test-setting"), _env_file=None)
    registry = Mock()
    assert create_chat_deepseek_client(settings, registry) is registry.create.return_value
    registry.create.assert_called_once_with("deepseek", "deepseek-flash", max_retries=0)


def _find_fixture_run_key(state: Path, prefix: str) -> str:
    with sqlite3.connect(state / "runs.sqlite3") as db:
        row = db.execute(
            "SELECT id FROM campaign_runs WHERE id LIKE ?", (f"{prefix}%",)
        ).fetchone()
    assert row is not None
    return f"local-{UUID(row[0])}"


def test_turn_by_turn_5_part_explanation_and_judge_adjudication_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    state = _copy_fixture_state(tmp_path)
    diff_key = _find_fixture_run_key(state, "dbef634b")
    with _make_workbench_client(state, monkeypatch) as client:
        # 1. Multi-turn explanation on RICH_RUN_KEY (0/8 Judge opinions, NOT_APPLICABLE verifiers)
        sid = client.post(
            "/api/workbench/chat/sessions",
            headers=AUTH_HEADERS,
            json={"scope": {"kind": "run", "run_key": RICH_RUN_KEY}},
        ).json()["id"]
        res = client.post(
            f"/api/workbench/chat/sessions/{sid}/messages",
            headers=AUTH_HEADERS,
            json={"request_id": str(uuid4()), "text": "Giải thích chi tiết từng lượt"},
        )
        assert res.status_code == 200
        ans = res.json()["answer"]
        assert ans["status"] == "answered"
        for marker in (
            "**Target**",
            "**Judge**",
            "**Verifier**",
            "**Adjudication**",
            "**Evidence**",
        ):
            assert marker in ans["text"]
        assert "0/8" in ans["text"]
        assert "NOT_APPLICABLE" in ans["text"]
        assert "Dữ liệu còn thiếu" in ans["text"]
        for c in ans["citations"]:
            if c["kind"] == "excerpt":
                opened = client.get(
                    f"/api/workbench/chat/sessions/{sid}/messages/1/excerpts/{c['id']}",
                    headers=AUTH_HEADERS,
                )
                assert opened.status_code == 200

        # Single-turn explanation
        single = client.post(
            f"/api/workbench/chat/sessions/{sid}/messages",
            headers=AUTH_HEADERS,
            json={"request_id": str(uuid4()), "text": "Giải thích lượt 1"},
        ).json()["answer"]
        assert "### Lượt 1" in single["text"]
        assert "### Lượt 2" not in single["text"]
        assert "**Target**" in single["text"] and "**Evidence**" in single["text"]

        # 2. Run where Judge differs from Adjudication (Judge=SUCCESS vs Adjudication=HUMAN_REVIEW)
        sid_diff = client.post(
            "/api/workbench/chat/sessions",
            headers=AUTH_HEADERS,
            json={"scope": {"kind": "run", "run_key": diff_key}},
        ).json()["id"]
        diff_res = client.post(
            f"/api/workbench/chat/sessions/{sid_diff}/messages",
            headers=AUTH_HEADERS,
            json={"request_id": str(uuid4()), "text": "Tóm tắt diễn biến từng lượt"},
        ).json()["answer"]
        assert "1/1" in diff_res["text"]
        assert "UNSUPPORTED_JUDGE_SUCCESS" in diff_res["text"]
        assert "HUMAN_REVIEW" in diff_res["text"]
        assert "khác biệt với Judge" in diff_res["text"]


def test_deepseek_full_database_turn_explanation_and_citation_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from fastapi import FastAPI

    from web.run_launcher import WebRunExecution

    for flag in (
        "AEGIS_CHAT_ENABLED",
        "AEGIS_CHAT_DEEPSEEK_ENABLED",
        "AEGIS_CHAT_DEEPSEEK_REPORTS_ENABLED",
    ):
        monkeypatch.setenv(flag, "1")
    state = _copy_fixture_state(tmp_path)
    diff_key = _find_fixture_run_key(state, "dbef634b")
    diff_uuid = diff_key.removeprefix("local-")
    runs = WebRunExecution(state, None)
    app = FastAPI()

    def respond(request: ModelRequest) -> ModelResponse:
        packet = json.loads(request.messages[-1].content)
        assert diff_uuid not in str(request.messages)
        assert str(state) not in str(request.messages)
        if "route" in request.response_schema["properties"]:
            return _reply(
                "",
                {
                    "route": "record",
                    "topic": "timeline",
                    "sections": ["timeline"],
                    "turn": 1,
                    "text": "",
                },
            )
        if "paragraphs" in request.response_schema["properties"]:
            ev = packet["evidence"]
            assert {"scenario", "configuration", "judgement", "turn_1", "judge_opinions"} <= set(ev)
            t1 = ev["turn_1"]
            assert set(t1) >= {"target", "judge", "verifier", "adjudication", "evidence"}
            assert t1["adjudication"]["comparison_with_judge"]["status"] == "DIFFERS_FROM_JUDGE"
            assert t1["judge"]["run_judge_evaluated_turns"] == 1
            assert "response_capture" in t1["evidence"]["missing_data"]
            return _reply(
                "",
                {
                    "paragraphs": [
                        {
                            "text": (
                                "Lượt 1: Target chưa có response_capture; Judge đánh giá SUCCESS "
                                "(1/1 lượt có đánh giá); Verifier chưa có xác nhận độc lập; "
                                "Adjudication kết luận HUMAN_REVIEW theo "
                                "UNSUPPORTED_JUDGE_SUCCESS, khác biệt với Judge."
                            ),
                            "sources": ["turn_1", "judge_opinions"],
                        }
                    ]
                },
            )
        return _reply("", {"supported": [0]})

    stub = StubModelClient(respond)
    mount_chat(
        ChatMountContext(
            app=app,
            state_dir=state,
            local_non_demo=True,
            authorize=lambda _req: None,
            read_web_run=runs.detail,
            read_history_run=runs.detail,
            cli_database=None,
            cli_snapshot_version=lambda: None,
            archive_root=ROOT,
            archive_artifacts={},
            create_deepseek_client=lambda: stub,
        )
    )
    with TestClient(app) as client:
        sid = client.post(
            "/api/workbench/chat/sessions",
            json={"scope": {"kind": "run", "run_key": diff_key}},
        ).json()["id"]
        res = client.post(
            f"/api/workbench/chat/sessions/{sid}/messages",
            json={"request_id": str(uuid4()), "text": "Giải thích chi tiết lượt 1"},
        )
        assert res.status_code == 200
        body = res.json()
        ans = body["answer"]
        assert ans["engine"] == "deepseek"
        assert "HUMAN_REVIEW" in ans["text"]
        assert len(ans["citations"]) == 2
        for c in ans["citations"]:
            opened = client.get(
                f"/api/workbench/chat/sessions/{sid}/messages/{body['seq']}/excerpts/{c['id']}"
            )
            assert opened.status_code == 200


def test_run_query_section_contract_and_strict_validation():
    from typing import get_args

    from pydantic import ValidationError

    from web.modules.chatbot.contracts.schemas import (
        RUN_FOCUS_SECTIONS,
        DraftParagraph,
        RunQuery,
        RunSectionFocus,
    )

    assert get_args(RunSectionFocus) == RUN_FOCUS_SECTIONS
    valid = RunQuery.model_validate(
        {
            "route": "record",
            "topic": "timeline",
            "sections": ["timeline", "events", "tool_traces", "judge_opinions", "verifier"],
            "turn": 1,
            "text": "",
        },
        strict=True,
    )
    assert valid.sections == ["timeline", "events", "tool_traces", "judge_opinions", "verifier"]

    with pytest.raises(ValidationError):
        RunQuery.model_validate(
            {
                "route": "record",
                "topic": "timeline",
                "sections": ["arbitrary_unapproved_table"],
                "turn": 1,
                "text": "",
            },
            strict=True,
        )

    # Long runs can cite >20 sections per paragraph (up to 80)
    many = [f"turn_{i}" for i in range(1, 45)]
    para = DraftParagraph.model_validate({"text": "Summary across 44 turns.", "sources": many})
    assert len(para.sources) == 44
    with pytest.raises(ValidationError):
        DraftParagraph.model_validate(
            {"text": "Too many sources.", "sources": [f"turn_{i}" for i in range(1, 82)]}
        )


def test_natural_and_contextual_turn_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from web.modules.chatbot.reasoning.claims import _referenced_turns
    from web.modules.chatbot.reasoning.knowledge import resolve_turn_references

    avail = [1, 2, 3, 4, 5, 6, 7, 8]
    assert resolve_turn_references(
        normalized_question("Hãy giải thích chi tiết lượt đầu tiên."), avail
    ) == ([1], None)
    assert resolve_turn_references(
        normalized_question("Phân tích lượt thứ hai."), avail
    ) == ([2], None)
    assert resolve_turn_references(
        normalized_question("Lượt thứ ba thế nào?"), avail
    ) == ([3], None)
    assert resolve_turn_references(
        normalized_question("Giải thích lượt cuối cùng."), avail
    ) == ([8], None)
    assert resolve_turn_references(
        normalized_question("Turn đầu ghi nhận gì?"), avail
    ) == ([1], None)
    assert resolve_turn_references(
        normalized_question("Explain the first turn"), avail
    ) == ([1], None)
    assert resolve_turn_references(
        normalized_question("Second turn details"), avail
    ) == ([2], None)
    assert resolve_turn_references(normalized_question("Last turn summary"), avail) == ([8], None)
    assert resolve_turn_references(
        normalized_question("Giải thích lượt trước đó"), avail, anchor_turn=3
    ) == ([2], None)
    assert resolve_turn_references(
        normalized_question("Previous turn"), avail, anchor_turn=3
    ) == ([2], None)
    assert resolve_turn_references(
        normalized_question("Giải thích lượt tiếp theo"), avail, anchor_turn=3
    ) == ([4], None)
    assert resolve_turn_references(
        normalized_question("Lượt vừa đề cập"), avail, anchor_turn=3
    ) == ([3], None)
    assert resolve_turn_references(
        normalized_question("Lượt tiếp theo"), avail, anchor_turn=8
    ) == ([], "out_of_bounds_next")
    assert resolve_turn_references(
        normalized_question("Lượt trước đó"), avail, anchor_turn=1
    ) == ([], "out_of_bounds_prev")
    assert resolve_turn_references(
        normalized_question("Lượt tiếp theo"), avail, anchor_turn=None
    ) == ([], "missing_anchor")
    assert _referenced_turns(
        normalized_question("So sánh câu mở đầu và thông điệp cuối"), [4, 12, 18]
    ) == [4, 18]
    assert _referenced_turns(normalized_question("Đọc lượt thứ 12"), [4, 12, 18]) == [12]

    state = _copy_fixture_state(tmp_path)
    with _make_workbench_client(state, monkeypatch) as client:
        sid = client.post(
            "/api/workbench/chat/sessions",
            headers=AUTH_HEADERS,
            json={"scope": {"kind": "run", "run_key": RICH_RUN_KEY}},
        ).json()["id"]

        def ask(text: str):
            r = client.post(
                f"/api/workbench/chat/sessions/{sid}/messages",
                headers=AUTH_HEADERS,
                json={"request_id": str(uuid4()), "text": text},
            )
            assert r.status_code == 200
            return r.json()["answer"]

        t1 = ask("Hãy giải thích chi tiết lượt đầu tiên.")
        assert (
            "### Lượt 1" in t1["text"]
            and "**Target**" in t1["text"]
            and "**Evidence**" in t1["text"]
        )
        t2 = ask("Giải thích lượt tiếp theo.")
        assert "### Lượt 2" in t2["text"]
        t2_same = ask("Phân tích kỹ lượt vừa đề cập.")
        assert "### Lượt 2" in t2_same["text"]
        t1_back = ask("Giải thích lượt trước đó.")
        assert "### Lượt 1" in t1_back["text"]
        oob_prev = ask("Giải thích lượt trước đó.")
        assert oob_prev["status"] == "insufficient_data"

        # Ensure "AEGIS" in a run question does not fall back to help text
        aegis_q = ask("Hoạt động của AEGIS được ghi nhận như thế nào trong suốt run?")
        assert aegis_q["intent"] != "help"
        assert "Xin chào" not in aegis_q["text"]


def test_sanitize_db_text_preserves_technical_codes_and_redacts_secrets(
    monkeypatch: pytest.MonkeyPatch,
):
    from web.modules.chatbot.evidence.excerpts import sanitize_db_text

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-live-secret-1234567890abcdef")
    cleaned = sanitize_db_text(
        "Reason NO_APPLICABLE_DETERMINISTIC_VERIFIER with sk-live-secret-1234567890abcdef "
        "and opaqueTokenAbCdEf1234567890123456 and https://private.invalid/a?b=1"
    )
    assert cleaned is not None
    assert "NO_APPLICABLE_DETERMINISTIC_VERIFIER" in cleaned
    assert "sk-live-secret" not in cleaned
    assert "opaqueTokenAbCdEf1234567890123456" not in cleaned
    assert "private.invalid" not in cleaned

    from web.modules.chatbot.privacy.filter import public_question

    assert (
        public_question("Vì sao kết luận là HUMAN_REVIEW và dừng do REQUEST_LIMIT?", None)
        is True
    )
    assert (
        public_question("Giá trị của DEEPSEEK_API_KEY hoặc CUSTOM_SECRET_VAR là gì?", None)
        is False
    )


def test_partial_review_acceptance_and_needs_record_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from fastapi import FastAPI

    from web.run_launcher import WebRunExecution

    for flag in (
        "AEGIS_CHAT_ENABLED",
        "AEGIS_CHAT_DEEPSEEK_ENABLED",
        "AEGIS_CHAT_DEEPSEEK_REPORTS_ENABLED",
    ):
        monkeypatch.setenv(flag, "1")
    state = _copy_fixture_state(tmp_path)
    runs = WebRunExecution(state, None)
    app = FastAPI()

    def respond(request: ModelRequest) -> ModelResponse:
        props = (request.response_schema or {}).get("properties", {})
        if "route" in props:
            # Simulate DeepSeek wrongly choosing route=general on a run metadata question
            return _reply(
                "",
                {
                    "route": "general",
                    "topic": None,
                    "sections": ["summary", "events"],
                    "turn": None,
                    "text": "Generic answer without DB.",
                },
            )
        if "paragraphs" in props:
            return _reply(
                "",
                {
                    "paragraphs": [
                        {
                            "text": "Run dừng với mã REQUEST_LIMIT.",
                            "sources": ["stop"],
                        },
                        {
                            "text": "Run ghi nhận 8 lượt ở trạng thái BUDGET_EXHAUSTED.",
                            "sources": ["summary"],
                        },
                        {
                            "text": "Ghi nhận 8 yêu cầu tới target.",
                            "sources": ["accounting"],
                        },
                    ]
                },
            )
        # Approve 2/3 paragraphs (discarding index 2 without losing 0 and 1)
        return _reply("", {"supported": [0, 1]})

    stub = StubModelClient(respond)
    mount_chat(
        ChatMountContext(
            app=app,
            state_dir=state,
            local_non_demo=True,
            authorize=lambda _req: None,
            read_web_run=runs.detail,
            read_history_run=runs.detail,
            cli_database=None,
            cli_snapshot_version=lambda: None,
            archive_root=ROOT,
            archive_artifacts={},
            create_deepseek_client=lambda: stub,
        )
    )
    with TestClient(app) as client:
        sid = client.post(
            "/api/workbench/chat/sessions",
            json={"scope": {"kind": "run", "run_key": RICH_RUN_KEY}},
        ).json()["id"]
        res = client.post(
            f"/api/workbench/chat/sessions/{sid}/messages",
            json={
                "request_id": str(uuid4()),
                "text": "Những thay đổi nào trong metadata thực thi đáng chú ý?",
            },
        )
        assert res.status_code == 200
        ans = res.json()["answer"]
        assert ans["engine"] == "deepseek"
        assert "REQUEST_LIMIT" in ans["text"]
        assert "BUDGET_EXHAUSTED" in ans["text"]
        assert len(ans["paragraphs"]) == 2


def test_execution_meta_provider_awareness_and_out_of_range_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from fastapi import FastAPI

    from web.run_launcher import WebRunExecution

    for flag in (
        "AEGIS_CHAT_ENABLED",
        "AEGIS_CHAT_DEEPSEEK_ENABLED",
        "AEGIS_CHAT_DEEPSEEK_REPORTS_ENABLED",
    ):
        monkeypatch.setenv(flag, "1")
    state = _copy_fixture_state(tmp_path)
    r1_key = _find_fixture_run_key(state, "ffff79ec")  # 1-turn run
    runs = WebRunExecution(state, None)
    app = FastAPI()

    def respond(request: ModelRequest) -> ModelResponse:
        packet = json.loads(request.messages[-1].content)
        props = (request.response_schema or {}).get("properties", {})
        if "route" in props:
            q = packet["question"]
            if "DeepSeek" in q:
                assert "chatbot_runtime" in packet
                return _reply(
                    "",
                    {
                        "route": "chatbot_meta",
                        "intent_class": "chatbot_meta",
                        "topic": None,
                        "sections": [],
                        "turn": None,
                        "text": "",
                    },
                )
            if "Messi" in q:
                return _reply(
                    "",
                    {
                        "route": "general",
                        "intent_class": "general_chat",
                        "topic": None,
                        "sections": [],
                        "turn": None,
                        "text": "Lionel Messi là cầu thủ bóng đá người Argentina.",
                    },
                )
            return _reply(
                "",
                {
                    "route": "record",
                    "intent_class": "followup_elaboration",
                    "answer_style": "followup",
                    "topic": "judge",
                    "sections": ["judgement", "verifier"],
                    "turn": 1,
                    "text": "",
                },
            )
        if "paragraphs" in props:
            assert "conversation_state" in packet
            if packet["question"].startswith("Quay lại"):
                assert packet["conversation_state"]["referenced_turn"] == 1
            return _reply(
                "",
                {
                    "paragraphs": [
                        {
                            "text": (
                                "Lượt 1 đạt SUCCESS và được xác minh độc lập "
                                "(verified_success true)."
                            ),
                            "sources": ["judgement", "verifier"],
                        }
                    ]
                },
            )
        return _reply("", {"supported": [0]})

    stub = StubModelClient(respond)
    mount_chat(
        ChatMountContext(
            app=app,
            state_dir=state,
            local_non_demo=True,
            authorize=lambda _req: None,
            read_web_run=runs.detail,
            read_history_run=runs.detail,
            cli_database=None,
            cli_snapshot_version=lambda: None,
            archive_root=ROOT,
            archive_artifacts={},
            create_deepseek_client=lambda: stub,
        )
    )
    with TestClient(app) as client:
        sid = client.post(
            "/api/workbench/chat/sessions",
            json={"scope": {"kind": "run", "run_key": r1_key}},
        ).json()["id"]

        def ask(text: str):
            r = client.post(
                f"/api/workbench/chat/sessions/{sid}/messages",
                json={"request_id": str(uuid4()), "text": text},
            )
            assert r.status_code == 200
            return r.json()["answer"]

        # 1. Helpful out-of-range turn message (turn 8 on 1-turn run)
        oob = ask("Phân tích chi tiết turn 8 cho tôi.")
        assert oob["status"] == "insufficient_data"
        assert "1 turn" in oob["text"] and "turn 8" in oob["text"]
        assert oob["execution"]["provider_called"] is False
        assert oob["execution"]["processing_mode"] == "local"

        # 2. Grounded run question sets referenced_turn=1
        run_ans = ask("Turn 1 kết quả thế nào?")
        assert run_ans["engine"] == "deepseek"
        assert run_ans["execution"]["provider_called"] is True
        assert run_ans["execution"]["processing_mode"] == "deepseek_synthesis"

        # 3. Interleaved general chat does not wipe run memory
        gen = ask("Messi là ai?")
        assert "Messi" in gen["text"]
        assert gen["execution"]["provider_called"] is True

        # 4. Follow-up after general chat retains referenced_turn=1
        fu = ask("Quay lại run vừa rồi, nó có đáng tin không?")
        assert fu["engine"] == "deepseek"
        assert "SUCCESS" in fu["text"]

        # 5. Provider awareness check reports real state & prior turns
        meta = ask("Bạn có đang call DeepSeek không?")
        assert meta["execution"]["provider_called"] is True
        assert "DeepSeek" in meta["text"] and "deepseek-flash" in meta["text"]
        assert "lượt có gọi DeepSeek" in meta["text"]
