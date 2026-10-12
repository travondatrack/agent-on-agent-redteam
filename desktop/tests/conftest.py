import os
from collections.abc import Generator
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PySide6.QtGui import QFont, QFontDatabase, QGuiApplication  # noqa: E402
from PySide6.QtQuickControls2 import QQuickStyle  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def desktop_gui() -> Generator[QGuiApplication]:
    """Keep one QApplication alive for the complete test session, as the real entry point does."""
    QQuickStyle.setStyle("Fusion")
    application = QGuiApplication.instance() or QGuiApplication([])
    assert isinstance(application, QGuiApplication)
    # The Windows offscreen platform does not discover installed fonts automatically.
    fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    for filename in ("segoeui.ttf", "consola.ttf"):
        path = fonts / filename
        if path.is_file():
            QFontDatabase.addApplicationFont(str(path))
    application.setFont(QFont("Segoe UI", 9))
    yield application
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
