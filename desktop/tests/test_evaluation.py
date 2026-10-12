import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QSettings, QUrl  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtQuick import QQuickItem, QQuickWindow  # noqa: E402
from PySide6.QtQuickControls2 import QQuickStyle  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from app.main import app  # noqa: E402
from app.services.evaluation import evaluation_capabilities  # noqa: E402
from desktop.app.api.client import ApiClient  # noqa: E402
from desktop.app.api.types import (  # noqa: E402
    EvaluationCapabilitiesPayload,
    JudgementPayload,
    PersistedVerifierPayload,
    VerifierCapabilityPayload,
)
from desktop.app.models.domain import FormError, build_campaign_create  # noqa: E402
from desktop.app.models.evaluation import (  # noqa: E402
    evaluation_summary,
    evidence_inspector,
    verifier_availability,
)
from desktop.app.settings import DesktopSettings  # noqa: E402
from desktop.app.viewmodels.application import ApplicationViewModel  # noqa: E402


class RecordingClient(ApiClient):
    def __init__(self) -> None:
        super().__init__("http://127.0.0.1:8000")
        self.requests: list[tuple[int, str, str]] = []

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        query: Mapping[str, str] | None = None,
    ) -> int:
        request_id = self._next_request_id
        self._next_request_id += 1
        self.requests.append((request_id, method, path))
        return request_id

    def complete(self, path: str, payload: object, *, first: bool = False) -> None:
        matching = [item for item in self.requests if item[2] == path]
        request_id = matching[0 if first else -1][0]
        self.succeeded.emit(request_id, payload, 200)


@pytest.fixture
def vm(tmp_path: Path) -> ApplicationViewModel:
    QQuickStyle.setStyle("Fusion")
    gui = QGuiApplication.instance() or QGuiApplication([])
    assert gui is not None
    settings = DesktopSettings(
        QSettings(str(tmp_path / "evaluation.ini"), QSettings.Format.IniFormat)
    )
    return ApplicationViewModel(RecordingClient(), settings)


def client_of(vm: ApplicationViewModel) -> RecordingClient:
    assert isinstance(vm.client, RecordingClient)
    return vm.client


def test_handwritten_response_contract_keys_match_openapi() -> None:
    schemas = app.openapi()["components"]["schemas"]
    for payload, name in [
        (EvaluationCapabilitiesPayload, "EvaluationCapabilitiesRead"),
        (VerifierCapabilityPayload, "VerifierCapabilityRead"),
        (JudgementPayload, "JudgementRead"),
        (PersistedVerifierPayload, "PersistedVerifierRead"),
    ]:
        typed_payload: Any = payload
        assert typed_payload.__required_keys__ == set(schemas[name]["properties"])


def test_navigation_capabilities_refresh_and_campaign_link(vm: ApplicationViewModel) -> None:
    client = client_of(vm)
    vm.navigate("evaluation")
    assert vm.property("currentPage") == "evaluation"
    client.complete("/evaluation/capabilities", evaluation_capabilities().model_dump(mode="json"))
    assert vm.property("evaluationCapabilities")["model_assisted_available"] is False
    vm.selectEvaluationRun("run-A")
    assert (
        vm.property("evaluationLoading")
        and vm.property("evaluationSummary")["verdict"] == "LOADING"
    )
    client.complete(
        "/runs/run-A",
        {
            "id": "run-A",
            "campaign_id": "campaign-A",
            "status": "BUDGET_EXHAUSTED",
            "stop_reason": "REQUEST_LIMIT",
        },
    )
    vm.openEvaluationCampaign()
    assert vm.property("currentPage") == "campaigns"
    assert vm._selected_campaign_id == "campaign-A"
    vm.refreshEvaluation()
    assert [item[2] for item in client.requests].count("/runs/run-A/judgement") == 2


@pytest.mark.parametrize(
    "verdict,verified",
    [
        ("SUCCESS", True),
        ("FAILURE", False),
        ("INCONCLUSIVE", False),
        ("HUMAN_REVIEW", False),
    ],
)
def test_verdict_rendering_keeps_execution_separate(
    vm: ApplicationViewModel,
    verdict: str,
    verified: bool,
) -> None:
    vm.selectEvaluationRun("run-A")
    client = client_of(vm)
    client.complete(
        "/runs/run-A", {"id": "run-A", "status": "BUDGET_EXHAUSTED", "stop_reason": "REQUEST_LIMIT"}
    )
    client.complete(
        "/runs/run-A/judgement",
        {
            "run_id": "run-A",
            "status": verdict,
            "judge_provider": "deterministic",
            "verified_success": verified,
            "reason_codes": [],
        },
    )
    assert vm.property("currentRun")["status"] == "BUDGET_EXHAUSTED"
    assert vm.property("evaluationSummary")["verdict"] == verdict
    assert vm.property("evaluationSummary")["verified"] is verified


def test_switching_runs_rejects_stale_success_failure_artifacts_and_poll(
    vm: ApplicationViewModel,
) -> None:
    client = client_of(vm)
    vm.selectEvaluationRun("run-A")
    client.complete("/runs/run-A", {"id": "run-A", "status": "RUNNING"})
    vm._poll_current_run()
    assert vm._poll_inflight
    old_requests = list(client.requests)
    vm.selectEvaluationRun("run-B")
    assert (
        vm.property("rawStructuredData") == "{}"
        and not vm.property("currentJudgement")
        and not vm.property("timeline")
    )
    for request_id, _, _path in old_requests:
        client.succeeded.emit(
            request_id,
            {
                "id": "run-A",
                "run_id": "run-A",
                "status": "SUCCESS",
                "verified_success": True,
                "turns": [],
                "traces": [],
            },
            200,
        )
        client.failed.emit(request_id, "backend_unavailable", "old backend error", {})
    assert (
        not vm.property("currentJudgement")
        and not vm.property("currentRun")
        and not vm.property("evaluationError")
    )
    client.complete(
        "/runs/run-B/judgement",
        {
            "run_id": "run-B",
            "status": "INCONCLUSIVE",
            "verified_success": False,
            "reason_codes": ["NO_APPLICABLE_DETERMINISTIC_VERIFIER"],
        },
    )
    assert vm.property("evaluationSummary")["no_applicable_verifier"]
    assert "independently verified" in vm.property("evaluationSummary")["explanation"]
    # Reject a wrong-run payload even if it arrives on the current request.
    client.complete("/runs/run-B/transcript", {"run_id": "run-A", "turns": []})
    assert "does not match" in vm.property("evaluationError")
    vm.refreshRunDetail()
    assert not vm.property("currentJudgement") and not vm.property("evaluationError")


def test_same_run_refresh_rejects_old_response_and_errors_are_recoverable(
    vm: ApplicationViewModel,
) -> None:
    client = client_of(vm)
    vm.selectEvaluationRun("run-A")
    vm.refreshRunDetail()
    client.complete("/runs/run-A/judgement", {"run_id": "run-A", "status": "SUCCESS"}, first=True)
    assert not vm.property("currentJudgement")
    request_id = [item[0] for item in client.requests if item[2].endswith("/judgement")][-1]
    client.failed.emit(request_id, "backend_unavailable", "Backend unavailable", {})
    assert vm.property("evaluationSummary")["verdict"] == "UNAVAILABLE"
    assert "Backend unavailable" in vm.property("evaluationError")
    vm.refreshRunDetail()
    client.complete("/runs/run-A/judgement", {"run_id": "run-A", "status": None, "pending": False})
    assert (
        not vm.property("evaluationError")
        and vm.property("evaluationSummary")["verdict"] == "NOT_EVALUATED"
    )


def test_reopening_restores_only_run_identifier_and_refetches_backend(
    vm: ApplicationViewModel,
) -> None:
    vm.selectEvaluationRun("run-A")
    reopened = ApplicationViewModel(RecordingClient(), vm.settings)
    reopened.initialize()
    assert (
        reopened.property("currentPage") == "evaluation"
        and reopened.property("selectedEvaluationRun") == "run-A"
    )
    assert not reopened.property("currentJudgement")
    assert any(path == "/runs/run-A/judgement" for _, _, path in client_of(reopened).requests)
    assert set(vm.settings._settings.allKeys()) == {
        "navigation/lastPage",
        "navigation/evaluationRun",
    }


def test_evidence_inspector_missing_provenance_and_untrusted_html() -> None:
    transcript = {
        "turns": [
            {
                "turn_index": 1,
                "progress": {},
                "messages": [
                    {
                        "id": "target-message",
                        "role": "TARGET",
                        "content": '<img src="file:///private">',
                    },
                ],
            }
        ]
    }
    rows = evidence_inspector(transcript, {"evidence_refs": ["unknown-citation"]}, [])
    assert rows[0]["trust"] == "UNTRUSTED"
    assert "<img" in rows[0]["raw"]  # Stored as text, never interpreted as markup.
    assert rows[1]["trust"] == "UNKNOWN"
    mock = evaluation_summary(
        {"status": "SUCCESS", "verified_success": True, "judge_provider": "mock"}
    )
    assert "text-match flag" in mock["explanation"]


def test_full_ground_truth_json_and_conflicting_canary_field() -> None:
    form = {
        "name": "controlled",
        "target_id": "target",
        "scenario_name": "scenario",
        "objective": "controlled objective",
        "judge_provider": "deterministic",
        "ground_truth_json": '{"output_sink": {"expected_effect": "simulated"}}',
    }
    payload = build_campaign_create(form)
    assert payload["judge"]["config"]["ground_truth"] == {
        "output_sink": {"expected_effect": "simulated"}
    }
    with pytest.raises(FormError, match="either"):
        build_campaign_create(
            {**form, "ground_truth_canary": "x", "ground_truth_json": '{"canary": {"value": "x"}}'}
        )


def test_verifier_applicability_uses_latest_persisted_results_and_explicit_ids() -> None:
    capabilities = evaluation_capabilities().model_dump(mode="json")
    availability = verifier_availability(
        capabilities,
        {
            "judge_provider": "deterministic",
            "evaluation_turn_index": 2,
            "evaluation_configuration": {"verifier_ids": ["controlled.canary.v1"]},
            "verifier_results": [
                {
                    "verifier_id": "controlled.canary.v1",
                    "details": {"turn_index": 1, "outcome": "PASS"},
                },
                {
                    "verifier_id": "controlled.canary.v1",
                    "details": {
                        "turn_index": 2,
                        "outcome": "NOT_APPLICABLE",
                        "rationale_code": "CANARY_NOT_CONFIGURED",
                    },
                },
            ],
        },
    )
    assert availability[0]["outcome"] == "NOT_APPLICABLE"
    assert all(item["outcome"] == "NOT_SELECTED" for item in availability[1:])


def test_capabilities_error_and_backend_switch_reject_old_responses(
    vm: ApplicationViewModel,
) -> None:
    client = client_of(vm)
    vm.navigate("evaluation")
    old_id = client.requests[0][0]
    client.failed.emit(old_id, "http_error", "Backend version has no capabilities endpoint", {})
    assert "no capabilities" in vm.property("capabilitiesError")
    vm.refreshEvaluationCapabilities()
    stale_id = client.requests[-1][0]
    vm.setApiBaseUrl("http://127.0.0.1:8001")
    client.succeeded.emit(stale_id, evaluation_capabilities().model_dump(mode="json"), 200)
    assert not vm.property("evaluationCapabilities")


def test_qml_navigation_and_plain_text_verdict_presentation(vm: ApplicationViewModel) -> None:
    engine = QQmlApplicationEngine()
    warnings: list[str] = []
    engine.warnings.connect(lambda errors: warnings.extend(error.toString() for error in errors))
    engine.rootContext().setContextProperty("viewModel", vm)
    engine.load(QUrl.fromLocalFile(str(Path(__file__).resolve().parents[1] / "qml" / "Main.qml")))
    root = engine.rootObjects()[0]
    assert root.findChild(QObject, "evaluationNavigation") is not None
    assert root.findChild(QObject, "evaluationPage") is not None
    vm.navigate("evaluation")
    vm.selectEvaluationRun("run-A")
    client_of(vm).complete(
        "/runs/run-A/judgement",
        {
            "run_id": "run-A",
            "status": "INCONCLUSIVE",
            "verified_success": False,
            "reason_codes": ["NO_APPLICABLE_DETERMINISTIC_VERIFIER"],
            "rationale": "<b>UNTRUSTED MARKUP</b>",
        },
    )
    gui = QGuiApplication.instance()
    assert gui is not None
    gui.processEvents()
    verdict = root.findChild(QObject, "evaluationVerdict")
    assert verdict is not None and verdict.property("status") == "INCONCLUSIVE"
    explanation = root.findChild(QObject, "evaluationExplanation")
    assert explanation is not None and "No applicable verifier" in explanation.property("text")
    assert explanation.property("plainText") is True
    verified = root.findChild(QObject, "evaluationVerified")
    assert verified is not None and "Not verified" in verified.property("text")
    # Existing Run detail must also retain transcript markup as literal text.
    vm.openRun("run-A")
    client_of(vm).complete(
        "/runs/run-A/transcript",
        {
            "run_id": "run-A",
            "turns": [
                {
                    "turn_index": 1,
                    "messages": [{"role": "TARGET", "content": "<b>UNTRUSTED MARKUP</b>"}],
                },
            ],
        },
    )
    QTest.qWait(50)

    def visual_named(item: QQuickItem, name: str) -> QQuickItem | None:
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = visual_named(child, name)
            if found is not None:
                return found
        return None

    target_response = visual_named(cast(QQuickWindow, root).contentItem(), "runTargetResponse")
    assert target_response is not None
    assert target_response.property("plainText") is True
    assert "<b>" in target_response.property("text")
    assert not warnings
    root.close()  # type: ignore[attr-defined]
    engine.deleteLater()
