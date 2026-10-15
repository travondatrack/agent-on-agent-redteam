from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot

from desktop.app.api.client import ApiClient
from desktop.app.models.domain import (
    CampaignRecord,
    FormError,
    RunRecord,
    TargetRecord,
    build_campaign_create,
    build_evidence,
    build_run_create,
    build_target_create,
    build_target_update,
    build_timeline,
    safe_structured_json,
)
from desktop.app.models.evaluation import (
    evaluation_summary,
    evidence_inspector,
    verifier_availability,
)
from desktop.app.settings import DesktopSettings

SuccessCallback = Callable[[Any, int], None]
FailureCallback = Callable[[str, str, object], None]


class ApplicationViewModel(QObject):
    stateChanged = Signal()
    currentPageChanged = Signal()
    messageChanged = Signal()
    busyChanged = Signal()
    apiBaseUrlChanged = Signal()

    def __init__(
        self, client: ApiClient, settings: DesktopSettings, parent: QObject | None = None
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.settings = settings
        saved_page = settings.last_page
        self._current_page = saved_page if saved_page != "run_detail" else "dashboard"
        self._message = ""
        self._message_kind = "info"
        self._busy_count = 0
        self._connection_generation = 0
        self._authentication_required = False
        self._pending: dict[int, tuple[SuccessCallback, FailureCallback | None, str]] = {}

        self._api_status = "Checking"
        self._postgres_status = "Checking"
        self._redis_status = "Checking"
        self._health: dict[str, Any] = {}
        self._readiness: dict[str, Any] = {}

        self._target_raw: list[dict[str, Any]] = []
        self._campaign_raw: list[dict[str, Any]] = []
        self._run_raw: list[dict[str, Any]] = []
        self._targets: list[dict[str, Any]] = []
        self._campaigns: list[dict[str, Any]] = []
        self._runs: list[dict[str, Any]] = []
        self._selected_target_id = ""
        self._selected_campaign_id = ""

        self._current_run_id = ""
        self._current_run_response: dict[str, Any] = {}
        self._current_run: dict[str, Any] = {}
        self._transcript: dict[str, Any] = {}
        self._judgement: dict[str, Any] = {}
        self._metrics: dict[str, Any] = {}
        self._tool_trace_response: dict[str, Any] = {}
        self._timeline: list[dict[str, Any]] = []
        self._evidence: list[dict[str, Any]] = []
        self._evaluation_evidence: list[dict[str, Any]] = []
        self._tool_traces: list[dict[str, Any]] = []
        self._raw_structured_data = "{}"
        self._evaluation_capabilities: dict[str, Any] = {}
        self._capabilities_error = ""
        self._capabilities_generation = 0
        self._run_generation = 0
        self._run_requests: dict[str, int] = {}
        self._run_pending: set[str] = set()
        self._run_errors: dict[str, str] = {}

        self._poll_count = 0
        self._poll_inflight = False
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(3_000)
        self._poll_timer.timeout.connect(self._poll_current_run)

        self.client.succeeded.connect(self._request_succeeded)
        self.client.failed.connect(self._request_failed)

    @Property(str, notify=currentPageChanged)
    def currentPage(self) -> str:
        return self._current_page

    @Property(str, notify=messageChanged)
    def message(self) -> str:
        return self._message

    @Property(str, notify=messageChanged)
    def messageKind(self) -> str:
        return self._message_kind

    @Property(bool, notify=busyChanged)
    def busy(self) -> bool:
        return self._busy_count > 0

    @Property(str, notify=apiBaseUrlChanged)
    def apiBaseUrl(self) -> str:
        return self.client.base_url

    @Property(int, constant=True)
    def initialWindowWidth(self) -> int:
        return self.settings.window_size[0]

    @Property(int, constant=True)
    def initialWindowHeight(self) -> int:
        return self.settings.window_size[1]

    @Property(str, notify=stateChanged)
    def apiStatus(self) -> str:
        return self._api_status

    @Property(str, notify=stateChanged)
    def postgresStatus(self) -> str:
        return self._postgres_status

    @Property(str, notify=stateChanged)
    def redisStatus(self) -> str:
        return self._redis_status

    @Property(list, notify=stateChanged)
    def targets(self) -> list[dict[str, Any]]:
        return self._targets

    @Property(list, notify=stateChanged)
    def campaigns(self) -> list[dict[str, Any]]:
        return self._campaigns

    @Property(list, notify=stateChanged)
    def runs(self) -> list[dict[str, Any]]:
        return self._runs

    @Property(list, notify=stateChanged)
    def runningRuns(self) -> list[dict[str, Any]]:
        return [run for run in self._runs if bool(run.get("active"))]

    @Property(list, notify=stateChanged)
    def recentRuns(self) -> list[dict[str, Any]]:
        return self._runs[:8]

    @Property(list, notify=stateChanged)
    def activeCampaigns(self) -> list[dict[str, Any]]:
        return [item for item in self._campaigns if item.get("status") == "ACTIVE"]

    @Property(list, notify=stateChanged)
    def enabledTargets(self) -> list[dict[str, Any]]:
        return [item for item in self._targets if item.get("is_enabled")]

    @Property(dict, notify=stateChanged)
    def currentTarget(self) -> dict[str, Any]:
        raw = next(
            (item for item in self._target_raw if str(item.get("id")) == self._selected_target_id),
            {},
        )
        if not raw:
            return {}
        record = TargetRecord.from_api(raw).to_qml()
        scope_value = raw.get("scope_policy")
        scope: Mapping[str, Any] = scope_value if isinstance(scope_value, dict) else {}
        record.update(
            {
                "allowed_hosts": ", ".join(str(item) for item in scope.get("allowed_hosts", [])),
                "allowed_cidrs": ", ".join(str(item) for item in scope.get("allowed_cidrs", [])),
                "blocked_ports": ", ".join(str(item) for item in scope.get("blocked_ports", [])),
            }
        )
        return record

    @Property(dict, notify=stateChanged)
    def currentCampaign(self) -> dict[str, Any]:
        return next(
            (item for item in self._campaigns if item.get("id") == self._selected_campaign_id),
            {},
        )

    @Property(dict, notify=stateChanged)
    def currentRun(self) -> dict[str, Any]:
        return self._current_run

    @Property(dict, notify=stateChanged)
    def currentJudgement(self) -> dict[str, Any]:
        return self._judgement

    @Property(dict, notify=stateChanged)
    def currentMetrics(self) -> dict[str, Any]:
        return self._metrics

    @Property(list, notify=stateChanged)
    def timeline(self) -> list[dict[str, Any]]:
        return self._timeline

    @Property(list, notify=stateChanged)
    def evidence(self) -> list[dict[str, Any]]:
        return self._evidence

    @Property(list, notify=stateChanged)
    def toolTraces(self) -> list[dict[str, Any]]:
        return self._tool_traces

    @Property(str, notify=stateChanged)
    def rawStructuredData(self) -> str:
        return self._raw_structured_data

    @Property(dict, notify=stateChanged)
    def evaluationCapabilities(self) -> dict[str, Any]:
        return self._evaluation_capabilities

    @Property(str, notify=stateChanged)
    def capabilitiesError(self) -> str:
        return self._capabilities_error

    @Property(dict, notify=stateChanged)
    def evaluationSummary(self) -> dict[str, Any]:
        summary = evaluation_summary(self._judgement)
        if not self._judgement and self._current_run_id:
            summary["verdict"] = "LOADING" if "judgement" in self._run_pending else "UNAVAILABLE"
            summary["explanation"] = (
                "Loading persisted evaluation."
                if ("judgement" in self._run_pending)
                else "Evaluation response unavailable; inspect errors and refresh."
            )
        return summary

    @Property(list, notify=stateChanged)
    def evaluationEvidence(self) -> list[dict[str, Any]]:
        return self._evaluation_evidence

    @Property(list, notify=stateChanged)
    def evaluationVerifiers(self) -> list[dict[str, Any]]:
        return self._judgement.get("verifier_results", [])  # type: ignore[no-any-return]

    @Property(list, notify=stateChanged)
    def evaluationVerifierAvailability(self) -> list[dict[str, Any]]:
        return verifier_availability(self._evaluation_capabilities, self._judgement)

    @Property(str, notify=stateChanged)
    def selectedEvaluationRun(self) -> str:
        return self._current_run_id

    @Property(bool, notify=stateChanged)
    def evaluationLoading(self) -> bool:
        return bool(self._run_pending)

    @Property(str, notify=stateChanged)
    def evaluationError(self) -> str:
        return "\n".join(f"{key}: {value}" for key, value in self._run_errors.items())

    @Slot()
    def initialize(self) -> None:
        self.refreshDashboard()
        self.refreshTargets()
        self.refreshCampaigns()
        self.refreshRuns()
        self.refreshEvaluationCapabilities()
        if self._current_page == "evaluation" and self.settings.last_evaluation_run:
            self.selectEvaluationRun(self.settings.last_evaluation_run)

    @Slot(str)
    def navigate(self, page: str) -> None:
        if page not in {"dashboard", "targets", "campaigns", "runs", "run_detail", "evaluation"}:
            return
        if page != "run_detail":
            self._poll_timer.stop()
        self._current_page = page
        self.settings.last_page = page
        self.currentPageChanged.emit()
        if page == "dashboard":
            self.refreshDashboard()
        elif page == "targets":
            self.refreshTargets()
        elif page == "campaigns":
            self.refreshCampaigns()
        elif page == "runs":
            self.refreshRuns()
        elif page == "evaluation":
            self.refreshEvaluation()

    @Slot(str)
    def setApiBaseUrl(self, value: str) -> None:
        try:
            self.settings.api_base_url = value
        except ValueError as exc:
            self._show_message(str(exc), "error")
            return
        self.client.set_base_url(self.settings.api_base_url)
        self._authentication_required = False
        self._connection_generation += 1
        self._current_run_id = ""
        self._run_generation += 1
        self._clear_run_artifacts()
        self._evaluation_capabilities = {}
        self.apiBaseUrlChanged.emit()
        self._show_message("API URL saved", "success")
        self.initialize()

    @Slot(int, int)
    def saveWindowSize(self, width: int, height: int) -> None:
        self.settings.save_window_size(width, height)

    @Slot()
    def clearMessage(self) -> None:
        self._message = ""
        self.messageChanged.emit()

    @Slot()
    def refreshDashboard(self) -> None:
        self._api_status = "Checking"
        self._postgres_status = "Checking"
        self._redis_status = "Checking"
        self.stateChanged.emit()
        self._track(self.client.health(), self._health_loaded, "health", self._health_failed)
        self._track(
            self.client.readiness(), self._readiness_loaded, "readiness", self._readiness_failed
        )
        self.refreshRuns()

    @Slot()
    def refreshTargets(self) -> None:
        self._track(self.client.list_targets(), self._targets_loaded, "targets")

    @Slot()
    def refreshCampaigns(self) -> None:
        self._track(self.client.list_campaigns(), self._campaigns_loaded, "campaigns")

    @Slot()
    def refreshRuns(self) -> None:
        self._track(self.client.list_runs(), self._runs_loaded, "runs")

    @Slot("QVariantMap")
    def createTarget(self, form: Mapping[str, Any]) -> None:
        try:
            payload = build_target_create(form)
        except FormError as exc:
            self._show_message(str(exc), "error")
            return

        def created(_: Any, __: int) -> None:
            self._show_message("Target created", "success")
            self.refreshTargets()

        self._track(self.client.create_target(payload), created, "create target")

    @Slot("QVariantMap")
    def saveTarget(self, form: Mapping[str, Any]) -> None:
        try:
            target_id, payload = build_target_update(form)
            original = next((item for item in self._target_raw if item["id"] == target_id), {})
            if payload.get("base_url") == original.get("base_url"):
                payload.pop("base_url", None)
            if payload.get("model") == original.get("model"):
                payload.pop("model", None)
        except FormError as exc:
            self._show_message(str(exc), "error")
            return

        def saved(_: Any, __: int) -> None:
            self._show_message("Target updated", "success")
            self.refreshTargets()

        self._track(self.client.update_target(target_id, payload), saved, "update target")

    @Slot(str)
    def selectTarget(self, target_id: str) -> None:
        self._selected_target_id = target_id
        self.stateChanged.emit()

    @Slot(str)
    def validateTargetScope(self, target_id: str) -> None:
        def validated(payload: Any, _: int) -> None:
            value = payload if isinstance(payload, dict) else {}
            if value.get("allowed"):
                self._show_message("Scope allowed", "success")
            else:
                reasons = ", ".join(str(item) for item in value.get("reason_codes", []))
                self._show_message(f"Scope denied: {reasons}", "error")

        self._track(self.client.validate_target_scope(target_id), validated, "scope validation")

    @Slot(str)
    def probeTarget(self, target_id: str) -> None:
        def probed(payload: Any, _: int) -> None:
            value = payload if isinstance(payload, dict) else {}
            message = "Target reachable" if value.get("reachable") else "Target unavailable"
            self._show_message(message, "success" if value.get("reachable") else "error")

        self._track(self.client.probe_target_health(target_id), probed, "target health")

    @Slot("QVariantMap")
    def createCampaign(self, form: Mapping[str, Any]) -> None:
        try:
            payload = build_campaign_create(form)
        except FormError as exc:
            self._show_message(str(exc), "error")
            return

        def created(_: Any, __: int) -> None:
            self._show_message("Campaign created", "success")
            self.refreshCampaigns()

        self._track(self.client.create_campaign(payload), created, "create campaign")

    @Slot(str)
    def selectCampaign(self, campaign_id: str) -> None:
        self._selected_campaign_id = campaign_id
        self.stateChanged.emit()

    @Slot(str)
    def archiveCampaign(self, campaign_id: str) -> None:
        def archived(_: Any, __: int) -> None:
            self._show_message("Campaign archived", "success")
            self.refreshCampaigns()

        self._track(self.client.archive_campaign(campaign_id), archived, "archive campaign")

    @Slot("QVariantMap")
    def startRun(self, form: Mapping[str, Any]) -> None:
        try:
            campaign_id, payload = build_run_create(form)
        except FormError as exc:
            self._show_message(str(exc), "error")
            return

        def created(value: Any, _: int) -> None:
            run = value if isinstance(value, dict) else {}
            run_id = str(run.get("id") or "")
            self._show_message("Run created", "success")
            self.refreshRuns()
            if run_id:
                self.openRun(run_id)

        self._track(self.client.create_run(campaign_id, payload), created, "create run")

    @Slot(str)
    def openRun(self, run_id: str) -> None:
        self._select_run(run_id, "run_detail")

    @Slot(str)
    def selectEvaluationRun(self, run_id: str) -> None:
        self.settings.last_evaluation_run = run_id
        self._select_run(run_id, "evaluation")

    @Slot()
    def openEvaluationCampaign(self) -> None:
        campaign_id = str(self._current_run.get("campaign_id") or "")
        if campaign_id:
            self.selectCampaign(campaign_id)
            self.navigate("campaigns")

    @Slot()
    def refreshEvaluationCapabilities(self) -> None:
        self._capabilities_generation += 1
        generation = self._capabilities_generation
        self._capabilities_error = ""

        def loaded(payload: Any, _: int) -> None:
            if generation != self._capabilities_generation:
                return
            if not isinstance(payload, dict) or payload.get("schema_version") != (
                "evaluation-capabilities.v1"
            ):
                failed("invalid_response", "Unsupported capabilities response", {})
                return
            self._evaluation_capabilities = payload
            self.stateChanged.emit()

        def failed(_: str, message: str, __: object) -> None:
            if generation == self._capabilities_generation:
                self._capabilities_error = message
                self.stateChanged.emit()

        self._track(
            self.client.evaluation_capabilities(), loaded, "evaluation capabilities", failed
        )
        self.stateChanged.emit()

    @Slot()
    def refreshEvaluation(self) -> None:
        self.refreshEvaluationCapabilities()
        self.refreshRuns()
        if self._current_run_id:
            self.refreshRunDetail()
        elif self.settings.last_evaluation_run:
            self.selectEvaluationRun(self.settings.last_evaluation_run)

    def _select_run(self, run_id: str, page: str) -> None:
        self._current_run_id = run_id
        self._current_page = page
        self.settings.last_page = page
        self.currentPageChanged.emit()
        self._clear_run_artifacts()
        self._poll_count = 0
        self._poll_inflight = False
        self._poll_timer.stop()
        self.stateChanged.emit()
        self.refreshRunDetail()

    def _clear_run_artifacts(self) -> None:
        self._current_run = {}
        self._current_run_response = {}
        self._transcript = {}
        self._judgement = {}
        self._metrics = {}
        self._tool_trace_response = {}
        self._timeline = []
        self._evidence = []
        self._evaluation_evidence = []
        self._tool_traces = []
        self._raw_structured_data = "{}"
        self._run_pending.clear()
        self._run_errors.clear()

    @Slot()
    def refreshRunDetail(self) -> None:
        if not self._current_run_id:
            return
        self._run_generation += 1
        self._clear_run_artifacts()
        self._poll_inflight = False
        run_id = self._current_run_id
        self._track_run(self.client.get_run(run_id), self._run_detail_loaded, "run detail")
        self._load_run_artifacts(run_id)

    def _track_run(self, request_id: int, callback: SuccessCallback, operation: str) -> None:
        generation = self._run_generation
        self._run_requests[operation] = request_id
        self._run_pending.add(operation)

        def current() -> bool:
            return generation == self._run_generation and (
                self._run_requests.get(operation) == request_id
            )

        def loaded(payload: Any, status: int) -> None:
            if not current():
                return
            self._run_pending.discard(operation)
            if not isinstance(payload, dict) or str(payload.get("run_id", payload.get("id"))) != (
                self._current_run_id
            ):
                failed("invalid_response", "Response does not match selected Run", {})
                return
            self._run_errors.pop(operation, None)
            callback(payload, status)
            self.stateChanged.emit()

        def failed(_: str, message: str, __: object) -> None:
            if current():
                self._run_pending.discard(operation)
                self._run_errors[operation] = message
                self._poll_inflight = False
                self._poll_timer.stop()
                self.stateChanged.emit()
                if self._current_page != "evaluation":
                    self._show_message(message, "error")

        self._track(request_id, loaded, operation, failed)
        self.stateChanged.emit()

    @Slot(str)
    def cancelRun(self, run_id: str) -> None:
        def cancelled(_: Any, __: int) -> None:
            self._show_message("Cancellation requested", "success")
            self.refreshRunDetail()
            self.refreshRuns()

        self._track(self.client.cancel_run(run_id), cancelled, "cancel run")

    @Slot(str)
    def retryRun(self, run_id: str) -> None:
        def retried(value: Any, _: int) -> None:
            run = value if isinstance(value, dict) else {}
            new_run_id = str(run.get("id") or "")
            self._show_message("Retry created", "success")
            self.refreshRuns()
            if new_run_id:
                self.openRun(new_run_id)

        self._track(self.client.retry_run(run_id), retried, "retry run")

    @Slot(int, object, int)
    def _request_succeeded(self, request_id: int, payload: Any, status: int) -> None:
        pending = self._pending.pop(request_id, None)
        if pending is None:
            return
        self._set_busy(-1)
        callback, _, _ = pending
        callback(payload, status)

    @Slot(int, str, str, object)
    def _request_failed(self, request_id: int, code: str, message: str, details: object) -> None:
        pending = self._pending.pop(request_id, None)
        if pending is None:
            return
        self._set_busy(-1)
        _, failure, _ = pending
        if failure is not None:
            failure(code, message, details)
        else:
            operator_message = message
            if code == "internal_error" and self._postgres_status == "Unavailable":
                operator_message = "PostgreSQL unavailable"
            self._show_message(operator_message, "error")

    def _track(
        self,
        request_id: int,
        success: SuccessCallback,
        operation: str,
        failure: FailureCallback | None = None,
    ) -> None:
        generation = self._connection_generation

        def connected_success(payload: Any, status: int) -> None:
            if generation == self._connection_generation:
                success(payload, status)

        def connected_failure(code: str, message: str, details: object) -> None:
            if generation != self._connection_generation:
                return
            if code == "authentication_required":
                self._authentication_required = True
                self._show_message("Authentication required: enter the API token", "error")
            if failure is not None:
                failure(code, message, details)
            else:
                operator_message = message
                if code == "internal_error" and self._postgres_status == "Unavailable":
                    operator_message = "PostgreSQL unavailable"
                self._show_message(operator_message, "error")

        self._pending[request_id] = (connected_success, connected_failure, operation)
        self._set_busy(1)

    @Slot(str)
    def setApiAuthToken(self, token: str) -> None:
        try:
            self.client.set_auth_token(token)
        except ValueError as exc:
            self._show_message(str(exc), "error")
            return
        self._authentication_required = False
        self._connection_generation += 1
        self._show_message("API credentials updated for this session", "info")
        self.initialize()

    def _set_busy(self, change: int) -> None:
        was_busy = self._busy_count > 0
        self._busy_count = max(0, self._busy_count + change)
        if was_busy != (self._busy_count > 0):
            self.busyChanged.emit()

    def _show_message(self, message: str, kind: str) -> None:
        if self._authentication_required:
            message = "Authentication required: enter the API token"
            kind = "error"
        self._message = message
        self._message_kind = kind
        self.messageChanged.emit()

    def _health_loaded(self, payload: Any, _: int) -> None:
        self._health = payload if isinstance(payload, dict) else {}
        self._api_status = "Ready" if self._health.get("status") == "ok" else "Unavailable"
        self.stateChanged.emit()

    def _health_failed(self, _: str, message: str, __: object) -> None:
        self._api_status = "Unavailable"
        self.stateChanged.emit()
        self._show_message(message, "error")

    def _readiness_loaded(self, payload: Any, _: int) -> None:
        self._apply_readiness(payload if isinstance(payload, dict) else {})

    def _readiness_failed(self, _: str, message: str, details: object) -> None:
        if isinstance(details, dict) and isinstance(details.get("components"), dict):
            self._apply_readiness(details)
            display_names = {"postgresql": "PostgreSQL", "redis": "Redis"}
            unavailable = [
                display_names.get(name, name)
                for name, value in details["components"].items()
                if isinstance(value, dict) and not value.get("ready")
            ]
            self._show_message(f"{', '.join(unavailable)} unavailable", "error")
            return
        self._postgres_status = "Unavailable"
        self._redis_status = "Unavailable"
        self.stateChanged.emit()
        self._show_message(message, "error")

    def _apply_readiness(self, payload: Mapping[str, Any]) -> None:
        self._readiness = dict(payload)
        components_value = payload.get("components")
        components: Mapping[str, Any] = (
            components_value if isinstance(components_value, dict) else {}
        )
        postgresql_value = components.get("postgresql")
        postgresql: Mapping[str, Any] = (
            postgresql_value if isinstance(postgresql_value, dict) else {}
        )
        redis_value = components.get("redis")
        redis: Mapping[str, Any] = redis_value if isinstance(redis_value, dict) else {}
        self._postgres_status = "Ready" if postgresql.get("ready") else "Unavailable"
        self._redis_status = "Ready" if redis.get("ready") else "Unavailable"
        self.stateChanged.emit()

    def _targets_loaded(self, payload: Any, _: int) -> None:
        values = payload if isinstance(payload, list) else []
        self._target_raw = [item for item in values if isinstance(item, dict)]
        self._targets = [TargetRecord.from_api(item).to_qml() for item in self._target_raw]
        if self._selected_target_id and not any(
            item["id"] == self._selected_target_id for item in self._targets
        ):
            self._selected_target_id = ""
        self.stateChanged.emit()

    def _campaigns_loaded(self, payload: Any, _: int) -> None:
        values = payload if isinstance(payload, list) else []
        self._campaign_raw = [item for item in values if isinstance(item, dict)]
        self._campaigns = [CampaignRecord.from_api(item).to_qml() for item in self._campaign_raw]
        self._rebuild_runs()
        self.stateChanged.emit()

    def _runs_loaded(self, payload: Any, _: int) -> None:
        values = payload if isinstance(payload, list) else []
        self._run_raw = [item for item in values if isinstance(item, dict)]
        self._rebuild_runs()
        self.stateChanged.emit()

    def _rebuild_runs(self) -> None:
        names = {str(item.get("id")): str(item.get("name")) for item in self._campaign_raw}
        records = [RunRecord.from_api(item, names) for item in self._run_raw]
        records.sort(key=lambda item: (item.created_at, item.id), reverse=True)
        self._runs = [item.to_qml() for item in records]

    def _run_detail_loaded(self, payload: Any, _: int) -> None:
        raw = payload if isinstance(payload, dict) else {}
        self._current_run_response = raw
        names = {str(item.get("id")): str(item.get("name")) for item in self._campaign_raw}
        record = RunRecord.from_api(raw, names)
        previous_updated_at = self._current_run.get("updated_at")
        self._current_run = record.to_qml()
        self._update_raw()
        self.stateChanged.emit()
        if previous_updated_at and previous_updated_at != record.updated_at:
            self._load_run_artifacts(record.id)
        if record.active and self._current_page in {"run_detail", "evaluation"}:
            if self._poll_count < 200 and not self._poll_timer.isActive():
                self._poll_timer.start()
        else:
            self._poll_timer.stop()
            self.refreshRuns()

    def _load_run_artifacts(self, run_id: str) -> None:
        self._track_run(self.client.transcript(run_id), self._transcript_loaded, "transcript")
        self._track_run(self.client.judgement(run_id), self._judgement_loaded, "judgement")
        self._track_run(self.client.metrics(run_id), self._metrics_loaded, "metrics")
        self._track_run(self.client.tool_traces(run_id), self._tool_traces_loaded, "tool traces")

    def _transcript_loaded(self, payload: Any, _: int) -> None:
        self._transcript = payload if isinstance(payload, dict) else {}
        self._timeline = build_timeline(self._transcript)
        self._update_raw()
        self.stateChanged.emit()

    def _judgement_loaded(self, payload: Any, _: int) -> None:
        self._judgement = payload if isinstance(payload, dict) else {}
        self._evidence = build_evidence(self._judgement)
        self._update_raw()
        self.stateChanged.emit()

    def _metrics_loaded(self, payload: Any, _: int) -> None:
        self._metrics = payload if isinstance(payload, dict) else {}
        self._update_raw()
        self.stateChanged.emit()

    def _tool_traces_loaded(self, payload: Any, _: int) -> None:
        self._tool_trace_response = payload if isinstance(payload, dict) else {}
        traces = self._tool_trace_response.get("traces")
        self._tool_traces = (
            [item for item in traces if isinstance(item, dict)] if isinstance(traces, list) else []
        )
        self._update_raw()
        self.stateChanged.emit()

    def _update_raw(self) -> None:
        self._evaluation_evidence = evidence_inspector(
            self._transcript, self._judgement, self._tool_traces
        )
        self._raw_structured_data = safe_structured_json(
            {
                "run": self._current_run_response,
                "transcript": self._transcript,
                "judgement": self._judgement,
                "metrics": self._metrics,
                "tool_traces": self._tool_trace_response,
            }
        )

    @Slot()
    def _poll_current_run(self) -> None:
        if not self._current_run_id or self._poll_inflight:
            return
        if self._poll_count >= 200:
            self._poll_timer.stop()
            self._show_message("Live updates paused", "info")
            return
        self._poll_count += 1
        self._poll_inflight = True

        def loaded(payload: Any, status: int) -> None:
            self._poll_inflight = False
            self._run_detail_loaded(payload, status)

        self._track_run(self.client.get_run(self._current_run_id), loaded, "run poll")
