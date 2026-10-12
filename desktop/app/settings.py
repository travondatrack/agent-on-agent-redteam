from __future__ import annotations

from urllib.parse import urlsplit

from PySide6.QtCore import QSettings


class DesktopSettings:
    """Small local preference store. No credentials or backend state belong here."""

    DEFAULT_API_BASE_URL = "http://127.0.0.1:8000"
    LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

    def __init__(self, settings: QSettings | None = None) -> None:
        self._settings = settings or QSettings()

    @property
    def api_base_url(self) -> str:
        value = str(self._settings.value("connection/apiBaseUrl", self.DEFAULT_API_BASE_URL))
        try:
            return self.validate_api_base_url(value)
        except ValueError:
            return self.DEFAULT_API_BASE_URL

    @api_base_url.setter
    def api_base_url(self, value: str) -> None:
        self._settings.setValue("connection/apiBaseUrl", self.validate_api_base_url(value))

    @property
    def last_page(self) -> str:
        return str(self._settings.value("navigation/lastPage", "dashboard"))

    @last_page.setter
    def last_page(self, value: str) -> None:
        self._settings.setValue("navigation/lastPage", value)

    @property
    def window_size(self) -> tuple[int, int]:
        width = int(str(self._settings.value("window/width", 1280)))
        height = int(str(self._settings.value("window/height", 820)))
        return max(width, 960), max(height, 640)

    @property
    def last_evaluation_run(self) -> str:
        return str(self._settings.value("navigation/evaluationRun", ""))

    @last_evaluation_run.setter
    def last_evaluation_run(self, value: str) -> None:
        self._settings.setValue("navigation/evaluationRun", value)

    def save_window_size(self, width: int, height: int) -> None:
        self._settings.setValue("window/width", max(width, 960))
        self._settings.setValue("window/height", max(height, 640))

    @classmethod
    def validate_api_base_url(cls, value: str) -> str:
        normalized = value.strip().rstrip("/")
        parsed = urlsplit(normalized)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in cls.LOOPBACK_HOSTS:
            raise ValueError("API URL must use HTTP(S) on a loopback host")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("API URL must not contain credentials, query data, or fragments")
        if parsed.path not in {"", "/"}:
            raise ValueError("API URL must not contain a path")
        return normalized
