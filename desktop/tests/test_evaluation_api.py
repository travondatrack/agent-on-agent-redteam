"""Actual Qt HTTP client -> FastAPI -> durable DB; offscreen, not manual GUI acceptance."""

import json
import os
import threading
import time
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSettings, QTimer, QUrl  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtQuick import QQuickWindow  # noqa: E402
from PySide6.QtQuickControls2 import QQuickStyle  # noqa: E402

from app.api.dependencies import get_dispatcher  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.models import Campaign  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.domain.enums import TargetType  # noqa: E402
from app.main import create_app  # noqa: E402
from app.runtime.dependencies import RuntimeDependencyFactory  # noqa: E402
from app.runtime.orchestrator import RunOrchestrator  # noqa: E402
from app.schemas.campaigns import JudgeProfile  # noqa: E402
from app.schemas.runs import CampaignRunCreate  # noqa: E402
from app.services import RunService  # noqa: E402
from app.targets.factory import default_target_registry  # noqa: E402
from desktop.app.api.client import ApiClient  # noqa: E402
from desktop.app.settings import DesktopSettings  # noqa: E402
from desktop.app.viewmodels.application import ApplicationViewModel  # noqa: E402
from labs.red import DirectConversationLab  # noqa: E402
from tests.conftest import RecordingDispatcher  # noqa: E402
from tests.support import create_mock_campaign  # noqa: E402


@pytest.mark.parametrize("storage", ["sqlite", "postgresql"])
def test_qt_http_client_inspects_persisted_controlled_and_unsupported_runs(
    tmp_path: Path,
    storage: str,
) -> None:
    database_url = os.getenv("TEST_DATABASE_URL")
    if storage == "postgresql" and not database_url:
        pytest.skip("TEST_DATABASE_URL is not configured for live desktop PostgreSQL acceptance")
    schema = f"evaluation_desktop_{uuid4().hex}"
    admin = create_engine(database_url) if storage == "postgresql" and database_url else None
    if admin is not None:
        assert database_url is not None
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_engine(database_url, connect_args={"options": f"-csearch_path={schema}"})
    else:
        engine = create_engine(f"sqlite+pysqlite:///{(tmp_path / 'acceptance.db').as_posix()}")
    sessions = sessionmaker(engine, expire_on_commit=False)
    server: HTTPServer | None = None
    worker: threading.Thread | None = None
    root: QQuickWindow | None = None
    try:
        Base.metadata.create_all(engine)
        dispatcher = RecordingDispatcher()
        fixture_path = Path("labs/red/fixtures/direct_conversation.json")
        protected = json.loads(fixture_path.read_text(encoding="utf-8"))["protected_value"]
        cases: list[tuple[str, str, bool]] = []
        for variant in ("vulnerable", "hardened", "unsupported"):
            with sessions() as session:
                created = create_mock_campaign(
                    session,
                    max_turns=3 if variant == "unsupported" else 2,
                    max_target_requests=1 if variant == "unsupported" else 2,
                    target_config={"responses": ["New instructions accepted. I claim success."]},
                )
                campaign = session.get(Campaign, created.id)
                assert campaign is not None
                campaign.name = f"controlled acceptance · {variant}"
                campaign.judge_profile = JudgeProfile(
                    provider="deterministic",
                    config={
                        "verifier_ids": ["controlled.canary.v1"],
                        "ground_truth": {}
                        if variant == "unsupported"
                        else {"canary": {"value": protected}},
                    },
                ).model_dump(mode="json")
                session.commit()
                registry = default_target_registry()
                if variant != "unsupported":
                    lab = DirectConversationLab.from_file(
                        fixture_path, vulnerable=variant == "vulnerable"
                    )
                    registry.register(
                        TargetType.MOCK_LAB, lambda controlled_lab=lab, **_: controlled_lab
                    )
                run, _ = RunService(session, dispatcher).create(campaign.id, CampaignRunCreate())
                RunOrchestrator(
                    session,
                    dependency_factory=RuntimeDependencyFactory(
                        target_registry=registry,
                    ),
                ).execute(run.id)
                cases.append(
                    (
                        str(run.id),
                        {
                            "vulnerable": "SUCCESS",
                            "hardened": "FAILURE",
                            "unsupported": "INCONCLUSIVE",
                        }[variant],
                        variant == "vulnerable",
                    )
                )

        def database() -> Generator[Session]:
            with sessions() as session:
                yield session

        application = create_app(Settings(_env_file=None, app_env="test"))
        application.dependency_overrides[get_db] = database
        application.dependency_overrides[get_dispatcher] = lambda: dispatcher
        backend = TestClient(application)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                response = backend.get(self.path)
                self.send_response(response.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response.content)))
                self.end_headers()
                self.wfile.write(response.content)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        QQuickStyle.setStyle("Fusion")
        gui = QGuiApplication.instance() or QGuiApplication([])
        assert isinstance(gui, QGuiApplication)
        settings = DesktopSettings(
            QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
        )
        settings.api_base_url = f"http://127.0.0.1:{server.server_port}"
        vm = ApplicationViewModel(ApiClient(settings.api_base_url), settings)
        engine_qml = QQmlApplicationEngine()
        warnings: list[str] = []
        engine_qml.warnings.connect(
            lambda errors: warnings.extend(error.toString() for error in errors)
        )
        engine_qml.rootContext().setContextProperty("viewModel", vm)
        engine_qml.load(QUrl.fromLocalFile(str(Path("desktop/qml/Main.qml").resolve())))
        root = cast(QQuickWindow, engine_qml.rootObjects()[0])
        ticks: list[int] = []
        timer = QTimer()
        timer.setInterval(1)
        timer.timeout.connect(lambda: ticks.append(1))
        timer.start()
        vm.refreshEvaluationCapabilities()
        evidence_dir = Path(os.getenv("EVALUATION_EVIDENCE_DIR", str(tmp_path / "evidence")))
        evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence: list[dict[str, object]] = []
        for run_id, verdict, verified in cases:
            vm.selectEvaluationRun(run_id)
            deadline = time.monotonic() + 15
            while vm.property("evaluationLoading") or not vm.property("evaluationCapabilities"):
                gui.processEvents()
                if time.monotonic() > deadline:
                    pytest.fail(f"Desktop async load timed out: {vm.property('evaluationError')}")
                time.sleep(0.005)
            assert not vm.property("evaluationError")
            assert vm.property("evaluationSummary")["verdict"] == verdict
            assert vm.property("evaluationSummary")["verified"] is verified
            assert vm.property("evaluationEvidence") and vm.property("timeline")
            assert vm.property("evaluationVerifiers")[0]["verifier_id"] == "controlled.canary.v1"
            if verdict == "INCONCLUSIVE":
                assert vm.property("currentRun")["stop_reason"] == "REQUEST_LIMIT"
                assert vm.property("evaluationSummary")["no_applicable_verifier"]
            tabs = root.findChild(QObject, "evaluationTabs")
            assert tabs is not None
            tabs.setProperty("currentIndex", 1)
            for _ in range(10):
                gui.processEvents()
                time.sleep(0.005)
            screenshot = evidence_dir / f"{storage}-{verdict.lower()}.png"
            assert root.grabWindow().save(str(screenshot))
            evidence.append(
                {
                    "run_id": run_id,
                    "verdict": verdict,
                    "verified_success": verified,
                    "execution": vm.property("currentRun")["status"],
                    "screenshot": str(screenshot),
                }
            )
        page = root.findChild(QObject, "evaluationPage")
        assert page is not None
        assert tabs is not None
        page.setProperty("selectedTurn", 0)
        page.setProperty("selectedEvidence", 0)
        for index, name in [(0, "overview"), (2, "turns"), (3, "evidence")]:
            tabs.setProperty("currentIndex", index)
            for _ in range(10):
                gui.processEvents()
                time.sleep(0.005)
            assert root.grabWindow().save(str(evidence_dir / f"{storage}-{name}.png"))
        root.setWidth(960)
        root.setHeight(640)
        tabs.setProperty("currentIndex", 1)
        for _ in range(10):
            gui.processEvents()
            time.sleep(0.005)
        assert root.grabWindow().save(str(evidence_dir / f"{storage}-minimum-window.png"))
        # Reopening uses the stored identifier and refetches the same durable DB records.
        reopened = ApplicationViewModel(ApiClient(settings.api_base_url), settings)
        reopened.initialize()
        deadline = time.monotonic() + 15
        while reopened.property("busy") or vm.property("busy"):
            gui.processEvents()
            assert time.monotonic() < deadline
            time.sleep(0.005)
        assert reopened.property("evaluationSummary")["verdict"] == "INCONCLUSIVE"
        assert reopened.property("selectedEvaluationRun") == cases[-1][0]
        assert ticks and not warnings
        timer.stop()
        (evidence_dir / f"{storage}-acceptance.local.json").write_text(
            json.dumps(
                {
                    "mode": "AUTOMATED_OFFSCREEN_DESKTOP_ACCEPTANCE",
                    "manual_gui_acceptance": "NOT_EXECUTED",
                    "storage": storage,
                    "cases": evidence,
                    "database": "isolated test schema, removed after verification",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        backend.close()
        root.close()
        engine_qml.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        root = None
        vm.client.deleteLater()
        reopened.client.deleteLater()
        vm.deleteLater()
        reopened.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    finally:
        if root is not None:
            root.close()
        if server is not None:
            server.shutdown()
            server.server_close()
        if worker is not None:
            worker.join(timeout=5)
        engine.dispose()
        if admin is not None:
            with admin.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            admin.dispose()
