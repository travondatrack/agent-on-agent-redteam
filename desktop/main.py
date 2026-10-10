from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QUrl
from PySide6.QtGui import QFont, QFontDatabase, QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle

from desktop.app.api.client import ApiClient
from desktop.app.settings import DesktopSettings
from desktop.app.viewmodels.application import ApplicationViewModel


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Agent-on-Agent Red Team desktop client")
    parser.add_argument(
        "--api-base-url",
        help="Loopback API URL to save in local desktop settings",
    )
    return parser.parse_args()


def main() -> int:
    arguments = _arguments()
    QCoreApplication.setOrganizationName("AgentRedTeam")
    QCoreApplication.setApplicationName("DesktopClient")
    QQuickStyle.setStyle("Fusion")
    application = QGuiApplication(sys.argv[:1])

    families = set(QFontDatabase.families())
    interface_family = "Segoe UI" if "Segoe UI" in families else QFont().defaultFamily()
    application.setFont(QFont(interface_family, 9))

    settings = DesktopSettings()
    if arguments.api_base_url:
        settings.api_base_url = arguments.api_base_url
    client = ApiClient(settings.api_base_url)
    view_model = ApplicationViewModel(client, settings)

    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("viewModel", view_model)
    qml_path = Path(__file__).resolve().parent / "qml" / "Main.qml"
    engine.load(QUrl.fromLocalFile(str(qml_path)))
    if not engine.rootObjects():
        return 1

    view_model.initialize()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
