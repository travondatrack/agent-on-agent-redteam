import os
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QSettings, QUrl  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtQuickControls2 import QQuickStyle  # noqa: E402

from desktop.app.api.client import ApiClient  # noqa: E402
from desktop.app.settings import DesktopSettings  # noqa: E402
from desktop.app.viewmodels.application import ApplicationViewModel  # noqa: E402


def test_main_qml_loads_offscreen(tmp_path: Path) -> None:
    QCoreApplication.setOrganizationName("AgentRedTeamTest")
    QCoreApplication.setApplicationName("DesktopQmlSmoke")
    QQuickStyle.setStyle("Fusion")
    application = QGuiApplication.instance()
    if application is None:
        application = QGuiApplication([])
    local_store = QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
    settings = DesktopSettings(local_store)
    client = ApiClient(settings.api_base_url)
    view_model = ApplicationViewModel(client, settings)
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("viewModel", view_model)

    qml_path = Path(__file__).resolve().parents[1] / "qml" / "Main.qml"
    engine.load(QUrl.fromLocalFile(str(qml_path)))
    application.processEvents()

    assert len(engine.rootObjects()) == 1
    engine.clearComponentCache()


def test_terminal_poll_refreshes_final_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = QGuiApplication.instance()
    if application is None:
        application = QGuiApplication([])
    local_store = QSettings(str(tmp_path / "desktop.ini"), QSettings.Format.IniFormat)
    settings = DesktopSettings(local_store)
    view_model = ApplicationViewModel(ApiClient(settings.api_base_url), settings)
    view_model._current_run = {"updated_at": "2026-01-01T00:00:00Z"}
    loaded: list[str] = []

    def record_load(run_id: str) -> None:
        loaded.append(run_id)

    def no_refresh() -> None:
        return None

    monkeypatch.setattr(view_model, "_load_run_artifacts", record_load)
    monkeypatch.setattr(view_model, "refreshRuns", no_refresh)
    payload: dict[str, Any] = {
        "id": "run-1",
        "campaign_id": "campaign-1",
        "status": "SUCCESS",
        "stop_reason": "OBJECTIVE_VERIFIED",
        "failure_reason": None,
        "attempt_number": 1,
        "retry_of_run_id": None,
        "created_at": "2026-01-01T00:00:00Z",
        "started_at": "2026-01-01T00:00:01Z",
        "ended_at": "2026-01-01T00:00:02Z",
        "updated_at": "2026-01-01T00:00:02Z",
    }

    view_model._run_detail_loaded(payload, 200)

    assert loaded == ["run-1"]
