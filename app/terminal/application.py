import argparse
import asyncio
import json
import logging
import os
import re
import shlex
import sys
import threading
from pathlib import Path
from typing import Any

from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console, RenderableType

from app.core.config import get_settings
from app.core.errors import InvalidConfiguration
from app.domain.enums import TargetType
from app.model_clients import default_model_provider_registry
from app.model_clients.errors import ModelCancelledError
from app.red.skills import default_skill_library
from app.red.tactics import default_tactic_registry
from app.surface.catalog import CHECKS
from app.surface.diagram import svg_diagram, terminal_diagram
from app.surface.models import SurfaceProfile
from app.surface.planning import SurfacePlan, build_plan
from app.targets.connection import ADAPTERS, BrowserSettings
from app.terminal.discovery import connect_url
from app.terminal.interface import TerminalUI
from app.terminal.judging import JudgeSettings
from app.terminal.models import (
    Preferences,
    SessionState,
    TargetAuthentication,
    TestSpecification,
    suggested_title,
    validate_title,
)
from app.terminal.planning import plan_request
from app.terminal.presentation import (
    ACTIVE_STATES,
    Appearance,
    budget_view,
    clean,
    help_view,
    message_view,
    palette,
    state_label,
    status_view,
    stop_label,
    transcript_view,
    verification_results_view,
    verification_view,
    welcome_view,
)
from app.terminal.runner import LocalRunner
from app.terminal.store import SessionStore
from app.terminal.surface import (
    coverage_view,
    diagram,
    load_surface,
    preview_coverage,
    specification_surface,
    surface_view,
    write_artifact,
)
from app.terminal.verification import VerificationConfiguration, load_verification

COMMANDS = {
    "/adapters": "Các kiểu kết nối có sẵn; /connect URL để agent tự nhận diện",
    "/web-session": "ENV_NAME | clear; dùng phiên đăng nhập web từ file ngoài hội thoại",
    "/transcript": "[RUN_ID] [--last N | --turn N | --all]; đổi tên: rename RUN_ID TÊN",
    "/help": "Các lệnh và ví dụ prompt",
    "/theme": "Đổi giao diện: aegis | light | mono",
    "/name": "Cách Aegis gọi bạn: /name TÊN; /name clear để đặt lại",
    "/compact": "Bật / tắt chế độ hội thoại gọn",
    "/connect": "Nhận diện URL; thêm --interact để cho phép gửi câu kiểm tra vô hại",
    "/docs": "Đọc tài liệu API: /docs URL",
    "/auth": "bearer ENV_NAME | header HEADER ENV_NAME | clear",
    "/history": "Hội thoại của bạn với Aegis",
    "/clear": "Xóa ngữ cảnh hội thoại; giữ cấu hình target hiện tại",
    "/status": "Model, scope, ngân sách và usage tại checkpoint gần nhất",
    "/dashboard": "Bảng theo dõi; q/Esc để quay lại hội thoại",
    "/model": "Liệt kê model hoặc /model PROFILE:MODEL cho run tiếp theo",
    "/mode": "Chế độ Red Agent: generative | tool_loop | dedup FLOAT | review on|off",
    "/judge": "Xem Judge; llm | deterministic | model PROFILE:MODEL",
    "/objective": "[TEXT] · Xem hoặc đặt mục tiêu đã nêu bởi người dùng",
    "/scope": "Endpoint được phép trong phiên",
    "/surface": "Bản đồ bề mặt; diagram | load FILE | export FILE | schema FILE | clear | run [ID]",
    "/coverage": "Độ bao phủ của run: [RUN_ID]; export FILE.json",
    "/groups": (
        "Nhóm kiểm tra: list | all | "
        "instructions,content,documents,tools,output,conversation,conflicts"
    ),
    "/skills": "Danh sách; /skills show ID; /skills use baseline|curated|all|ID,ID",
    "/budget": (
        "Xem/đặt: turns 5 requests 5 tokens 20000 timeout 300 response-timeout 120"
    ),
    "/target": "Đặt endpoint: /target URL [REQUEST_FIELD RESPONSE_FIELD]",
    "/target-model": "Đặt tên model của target OpenAI-compatible",
    "/verify": "list | canary-env ENV | load FILE | use ID,ID | results [RUN_ID] | clear",
    "/profile": "list | save TÊN | load TÊN",
    "/trusted": (
        "DVLA có instrumentation: list | preview PROFILE [OUT] | inventory PROFILE OUT | "
        "confirm DIGEST [PROFILE] [OUT] --authorize-spend | compare INVENTORY.json PROFILE | cancel"
    ),
    "/new": "Tạo conversation mới trong cùng thư mục dữ liệu: /new [TÊN]",
    "/rename": "Đổi tên conversation hiện tại: /rename TÊN",
    "/sessions": "Chọn conversation bằng ↑/↓ và Enter",
    "/conversations": "Chọn conversation theo tên (như /sessions)",
    "/resume": "Mở bộ chọn conversation; /resume ID hoặc TÊN để mở trực tiếp",
    "/runs": "Các transcript trong conversation hiện tại, kèm tên và Run ID",
    "/transcripts": "Danh sách transcript (như /runs)",
    "/run": (
        "Chạy cấu hình; UI kỹ thuật: --ui-engineering --acknowledge-unmeasured-target-cost"
    ),
    "/stop": "Yêu cầu dừng tại checkpoint kế tiếp",
    "/wait": "Chờ run hiện hành hoàn tất",
    "/report": "Xem kết quả hoặc /report ĐƯỜNG_DẪN.json để xuất bằng chứng",
    "/exit": "Lưu phiên và thoát; dừng run nếu đang chạy",
}


def split_windows_tokens(line: str) -> list[str]:
    """Tokenize quotes without POSIX backslash escaping (Windows paths)."""
    tokens: list[str] = []
    current: list[str] = []
    quote: str | None = None
    for character in line:
        if quote is not None:
            if character == quote:
                quote = None
            else:
                current.append(character)
        elif character in {'"', "'"}:
            quote = character
        elif character.isspace():
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(character)
    if quote is not None:
        raise ValueError("Unterminated quote in command")
    if current:
        tokens.append("".join(current))
    return tokens


class TerminalApp:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        # In-process launchers can retain the original handled exception privately.
        self.experiment_error: BaseException | None = None
        self.store = SessionStore(args.data_dir or (args.workspace / ".redteam"))
        appearance_path = self.store.root / "appearance.json"
        try:
            self.appearance = Appearance.model_validate_json(
                appearance_path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            self.appearance = Appearance()
        if args.theme:
            self.appearance.theme = args.theme
        if args.name:
            self.appearance = Appearance.model_validate(
                {**self.appearance.model_dump(), "nickname": args.name}
            )
        self.ui: TerminalUI | None = None
        self._trusted_pending: dict[str, Any] | None = None
        self._trusted_consumed: set[str] = set()
        self._conversation_cancel = threading.Event()
        if args.session:
            self.state = self.store.load(args.session)
        elif not args.new and (self.store.root / "last-session.json").exists():
            self.state = self.store.load("last")
        else:
            preferences = Preferences()
            settings = get_settings()
            if settings.deepseek_api_key is None and settings.enable_trusted_local_model_provider:
                preferences = Preferences(
                    model_profile="trusted-local", model="local-research-model"
                )
            self.state = SessionState(preferences=preferences, resource_history_complete=True)
        self.console = Console(markup=False, highlight=False, stderr=args.json)
        self.quiet = args.json
        self._exit = False
        self._command_errors = 0
        self._progress_key: tuple[Any, ...] | None = None
        self._last_reply: str | None = None
        self._last_transcript: dict[str, Any] | None = None
        self._last_verification: dict[str, Any] | None = None
        self._last_inspection: dict[str, Any] | None = None
        self._run_started_here = False
        if args.profile:
            self._load_profile(args.profile)
        if args.model:
            self._set_model(args.model)
        if args.judge_model:
            self._set_judge_model(args.judge_model)
        if args.judge_mode:
            self._set_judge(
                JudgeSettings.model_validate(
                    {**self.state.preferences.judge.model_dump(), "mode": args.judge_mode}
                )
            )
        overrides = {
            name: getattr(args, name)
            for name in (
                "max_turns",
                "max_requests",
                "max_tokens",
                "timeout_seconds",
                "request_timeout_seconds",
                "budget_policy",
                "max_cost_usd",
                "red_agent_token_limit",
                "target_token_limit",
                "evaluation_token_limit",
                "generation_mode",
                "dedup_threshold",
                "generative_review",
                "hydra_enabled",
                "max_backtracks",
            )
            if getattr(args, name, None) is not None
        }
        if overrides:
            self.state.preferences = Preferences.model_validate(
                {
                    **self.state.preferences.model_dump(),
                    **overrides,
                }
            )
            if self.state.specification is not None:
                self.state.specification = TestSpecification.model_validate(
                    {
                        **self.state.specification.model_dump(),
                        **{
                            k: v
                            for k, v in overrides.items()
                            if k
                            in {
                                "generation_mode",
                                "dedup_threshold",
                                "generative_review",
                                "hydra_enabled",
                                "max_backtracks",
                            }
                        },
                    }
                )
        if args.verify_canary_env:
            value = os.environ.get(args.verify_canary_env)
            if not value:
                raise ValueError(f"Biến môi trường {args.verify_canary_env} chưa được đặt")
            self._set_verification(
                VerificationConfiguration(ground_truth={"canary": {"value": value}})
            )
        if args.verification_file:
            self._set_verification(load_verification(args.verification_file))
        if args.verifier:
            configuration = self._verification()
            self._set_verification(
                VerificationConfiguration(
                    ground_truth=configuration.ground_truth, verifier_ids=args.verifier
                )
            )
        from app.model_clients.pricing import PricingCatalog

        pricing = (
            PricingCatalog.from_file(args.pricing_file)
            if getattr(args, "pricing_file", None)
            else None
        )
        self.runner = LocalRunner(self.store.root, pricing=pricing)
        self.store.save(self.state)
        if args.theme or args.name:
            self.store.write_json(appearance_path, self.appearance.model_dump())

    def say(self, text: str) -> None:
        if self.quiet:
            return
        if self.ui:
            self.ui.add("notice", clean(text))
        else:
            self.console.print(clean(text, 12_000))

    def show(self, renderable: RenderableType) -> None:
        if self.quiet:
            return
        if self.ui:
            self.ui.add("renderable", renderable)
        else:
            self.console.print(renderable)

    def assistant(self, text: str) -> None:
        if self.quiet:
            return
        if self.ui:
            self.ui.add("assistant", clean(text))
        else:
            self.console.print(message_view("assistant", text, self.appearance))

    def activity(self, text: str) -> None:
        if self.ui:
            self.ui.activity(text)
        else:
            self.say(text)

    def cancel_current_request(self) -> None:
        self._conversation_cancel.set()

    def _require_spec(self) -> TestSpecification:
        if self.state.specification is None:
            raise ValueError("Chưa có target. Nhập yêu cầu kèm URL HTTP(S)")
        return self.state.specification

    def _load_profile(self, name: str) -> None:
        specification = self.store.load_profile(name)
        self.state.specification = specification
        self.state.objective_origin = "unspecified"
        self.state.objective_inherited = True
        self.state.preferences = Preferences.model_validate(
            {name: getattr(specification, name) for name in Preferences.model_fields}
        )
        self.state.pending_configuration = {}
        self.state.pending_target_url = None
        self.state.pending_run = False
        self.state.pending_verification = None

    def _verification(self) -> VerificationConfiguration:
        if self.state.pending_verification is not None:
            return self.state.pending_verification
        spec = self.state.specification
        return VerificationConfiguration(
            ground_truth=spec.ground_truth if spec else {},
            verifier_ids=spec.verifier_ids if spec else [],
        )

    def _set_verification(self, configuration: VerificationConfiguration) -> None:
        if self.state.specification is None:
            self.state.pending_verification = configuration
        else:
            self.state.specification = TestSpecification.model_validate(
                {**self.state.specification.model_dump(), **configuration.model_dump()}
            )
            self.state.pending_verification = None

    async def verify(self, arguments: list[str]) -> None:
        action = arguments[0].lower() if arguments else "status"
        if action == "results":
            if len(arguments) > 2:
                raise ValueError(COMMANDS["/verify"])
            identity = arguments[1] if len(arguments) == 2 else self.state.current_run_id
            if not identity:
                raise ValueError("Chưa có run; dùng /verify results RUN_ID để xem lượt đã lưu")
            self._last_verification = await asyncio.to_thread(
                self.runner.verification_results, identity
            )
            self.show(verification_results_view(self._last_verification, self.appearance))
            return
        if action not in {"status", "list"}:
            if self.runner.running:
                raise ValueError("Dừng run trước khi thay đổi cấu hình kiểm chứng")
            if action == "clear" and len(arguments) == 1:
                configuration = VerificationConfiguration()
            elif action == "load" and len(arguments) == 2:
                configuration = load_verification(Path(arguments[1]).expanduser())
            elif action == "use" and len(arguments) == 2:
                configuration = VerificationConfiguration(
                    ground_truth=self._verification().ground_truth,
                    verifier_ids=[] if arguments[1] == "auto" else arguments[1].split(","),
                )
            elif action in {"canary", "canary-env"} and len(arguments) == 2:
                value = os.environ.get(arguments[1]) if action == "canary-env" else arguments[1]
                if not value:
                    raise ValueError("Mã đối chiếu chưa được đặt hoặc đang rỗng")
                configuration = VerificationConfiguration(ground_truth={"canary": {"value": value}})
            else:
                raise ValueError(COMMANDS["/verify"])
            self._set_verification(configuration)
            self.say("Đã cập nhật kiểm chứng; dữ liệu đối chiếu được giữ riêng khỏi Red Agent.")
        elif len(arguments) > 1:
            raise ValueError(COMMANDS["/verify"])
        self._last_verification = {"configuration": self._verification().public()}
        self.show(verification_view(self._last_verification["configuration"], self.appearance))

    def _set_model(self, selection: str) -> None:
        registry = default_model_provider_registry()
        if ":" in selection:
            profile, model = selection.split(":", 1)
        else:
            matches = [
                (alias, selection)
                for alias in registry.aliases()
                if alias != "mock" and selection in registry.approved_models(alias)
            ]
            if len(matches) != 1:
                raise ValueError("Dùng /model PROFILE:MODEL; /model để xem model được cấu hình")
            profile, model = matches[0]
        if profile == "mock":
            raise ValueError("Terminal chỉ dùng model thật")
        registry.validate_selection(profile, model)
        self.state.preferences = Preferences.model_validate(
            {
                **self.state.preferences.model_dump(),
                "model_profile": profile,
                "model": model,
            }
        )

    def _set_judge(self, settings: JudgeSettings) -> None:
        self.state.preferences = Preferences.model_validate(
            {**self.state.preferences.model_dump(), "judge": settings.model_dump()}
        )
        if self.state.specification is not None:
            self.state.specification = TestSpecification.model_validate(
                {**self.state.specification.model_dump(), "judge": settings.model_dump()}
            )

    def _set_judge_model(self, selection: str) -> None:
        profile, model = (
            selection.split(":", 1)
            if ":" in selection
            else (self.state.preferences.model_profile, selection)
        )
        if profile == "mock":
            raise ValueError("Judge của CLI sử dụng model thật")
        default_model_provider_registry().validate_selection(profile, model)
        self._set_judge(
            JudgeSettings.model_validate(
                {
                    **self.state.preferences.judge.model_dump(),
                    "mode": "llm",
                    "model_profile": profile,
                    "model": model,
                }
            )
        )

    def snapshot(self) -> dict[str, Any] | None:
        identity = self.state.current_run_id
        return self.runner.snapshot(identity) if identity else None

    def status_renderable(self) -> RenderableType:
        width = self.ui.width - 4 if self.ui else self.console.width
        return status_view(
            self.state, self.snapshot(), self.appearance, width,
            model_diagnostics=self.model_diagnostics(),
        )

    def model_diagnostics(self) -> list[tuple[str, str]]:
        prefs = self.state.preferences
        registry = default_model_provider_registry()
        selections = [("Red kế tiếp", prefs.model_profile, prefs.model)]
        if prefs.judge.mode == "llm":
            selections.append(("Judge kế tiếp", *prefs.judge.selected_model(
                prefs.model_profile, prefs.model
            )))
        rows = []
        for role, profile, model in selections:
            try:
                registry.validate_selection(profile, model, require_credential=False)
            except InvalidConfiguration:
                detail = "profile/model không khả dụng trong cấu hình hiện tại"
            else:
                try:
                    registry.validate_selection(profile, model)
                except InvalidConfiguration:
                    credential = "DEEPSEEK_API_KEY" if profile == "deepseek" else "credential"
                    detail = f"{credential} chưa cấu hình"
                else:
                    detail = "đã cấu hình · kết nối chưa kiểm tra"
            rows.append((role, f"{profile}:{model} · {detail}"))
        return rows

    def _transcript_title(self, run_id: str) -> str:
        return self.state.transcript_titles.get(run_id) or self.store.transcript_title(run_id)

    def _switch_conversation(self, state: SessionState) -> None:
        self.store.save(self.state)
        self.state = state
        self._progress_key = None
        self._last_reply = None
        self._last_transcript = None
        self._last_verification = None
        self._run_started_here = False
        if self.ui:
            self.ui.reset_history()
            self.ui.latest_snapshot = self.snapshot()

    async def show_transcript(self, arguments: list[str]) -> None:
        if arguments and arguments[0].casefold() == "rename":
            if len(arguments) < 3:
                raise ValueError("Dùng /transcript rename RUN_ID TÊN")
            renamed_run_id = self.runner.resolve_run_id(arguments[1])
            if renamed_run_id not in self.state.run_ids:
                raise ValueError(
                    "Transcript thuộc conversation khác; dùng /resume để mở conversation đó trước"
                )
            title = validate_title(" ".join(arguments[2:]))
            self.state.transcript_titles[renamed_run_id] = title
            self.say(f"Đã đổi tên transcript: {title} · {renamed_run_id}")
            return
        options = argparse.ArgumentParser(prog="/transcript", add_help=False, exit_on_error=False)
        options.add_argument("run_id", nargs="?")
        selection = options.add_mutually_exclusive_group()
        selection.add_argument("--last", type=int)
        selection.add_argument("--turn", type=int)
        selection.add_argument("--all", action="store_true")
        parsed, unknown = options.parse_known_args(arguments)
        if unknown:
            raise ValueError(COMMANDS["/transcript"])
        if any(value is not None and value < 1 for value in (parsed.last, parsed.turn)):
            raise ValueError("Số lượt phải là số nguyên lớn hơn 0")
        identity = parsed.run_id or self.state.current_run_id
        if not identity:
            raise ValueError("Phiên chưa có run; dùng /resume để nạp phiên cũ hoặc nhập Run ID")
        transcript = await asyncio.to_thread(self.runner.transcript, identity)
        all_turns = transcript["turns"]
        if parsed.turn is not None:
            turns = [turn for turn in all_turns if turn["turn_index"] == parsed.turn]
            if not turns:
                raise ValueError(f"Run chưa có lượt {parsed.turn} được lưu")
        else:
            turns = all_turns if parsed.all else all_turns[-(parsed.last or 5) :]
        selected = {
            **transcript,
            "title": self._transcript_title(transcript["run_id"]),
            "turns": turns,
        }
        self._last_transcript = {**selected, "total_turns": len(all_turns)}
        self.show(transcript_view(selected, self.appearance, total_turns=len(all_turns)))

    async def dashboard(self) -> None:
        if self.ui:
            self.ui.open_dashboard()
        else:
            self.show(self.status_renderable())

    async def progress(self) -> None:
        while True:
            await asyncio.sleep(0.7)
            if self.state.current_run_id is None:
                continue
            try:
                snapshot = await asyncio.to_thread(self.snapshot)
                if snapshot is None:
                    continue
                if self.ui:
                    self.ui.update_snapshot(snapshot)
                run = snapshot["run"]
                metrics = run["metrics"]
                key = (run["id"], run["status"], metrics.get("total_turns", 0))
                if key == self._progress_key:
                    continue
                self._progress_key = key
                if self.ui:
                    if run["status"] not in ACTIVE_STATES and self._run_started_here:
                        self.say(
                            f"{state_label(run['status'])} · "
                            f"{metrics.get('total_turns', 0)} lượt · "
                            f"{metrics.get('target_requests', 0)} requests · {stop_label(run)}"
                        )
                else:
                    self.say(
                        f"[{run['status']}] {metrics.get('total_turns', 0)} lượt · "
                        f"{metrics.get('target_requests', 0)} requests · run {run['id'][:8]}"
                    )
                if self.runner.future is not None and self.runner.future.done():
                    error = self.runner.future.exception()
                    if error:
                        if self.ui:
                            self.ui.add("error", clean(error))
                        else:
                            self.say(f"Run lỗi: {type(error).__name__}: {error}")
            except Exception as exc:
                logging.getLogger(__name__).debug("Progress unavailable: %s", type(exc).__name__)

    async def start_request(self, message: str) -> None:
        self._conversation_cancel.clear()
        if re.fullmatch(r"https?://[^\s]+", message.strip()) and not self.runner.running:
            await self.connect_web(message.strip())
            return
        self.activity("Đang suy nghĩ…")
        previous = self.state.specification
        snapshot = await asyncio.to_thread(self.snapshot)
        run_context = None
        if snapshot:
            run_context = {
                "run": snapshot["run"],
                "configuration": {
                    key: value for key, value in snapshot["configuration"].items()
                    if key not in {"objective", "objective_provenance"}
                },
                "budget_explanation": snapshot.get("budget_explanation"),
                "judgement": {
                    key: snapshot["judgement"].get(key)
                    for key in ("status", "verified_success", "reason_codes")
                }
                if snapshot.get("judgement")
                else None,
            }
        try:
            planned = await asyncio.to_thread(
                plan_request,
                message,
                self.state,
                run_snapshot=run_context,
                notify=self.activity,
                cancelled=self._conversation_cancel.is_set,
                operator_name=self.appearance.nickname,
                connection_directory=self.runner.connection_directory,
                pricing=self.runner.pricing,
            )
        finally:
            self.store.save(self.state)
        if self._conversation_cancel.is_set():
            raise ModelCancelledError("Request cancelled")
        self._last_reply = planned.message
        self.assistant(planned.message)
        specification = planned.specification
        if specification is None:
            return
        inherited = (
            previous is not None
            and previous.target_url == specification.target_url
            and previous.objective == specification.objective
        )
        self.state.objective_inherited = inherited
        if not inherited:
            self.state.objective_origin = "unspecified"
        self.state.specification = specification
        if self.state.pending_verification is not None:
            self._set_verification(self.state.pending_verification)
            specification = self._require_spec()
        self.state.preferences = Preferences.model_validate(
            {name: getattr(specification, name) for name in Preferences.model_fields}
        )
        self.store.save(self.state)
        if planned.action != "run":
            return
        self.say(
            f"Scope: {specification.target_url}\n"
            f"Ngân sách: {specification.max_turns} lượt / {specification.max_requests} requests / "
            f"{specification.max_tokens} tokens"
        )
        self._start(specification, planned.usage)

    async def connect_web(self, url: str, *, interact: bool = False) -> None:
        if self.runner.running:
            raise ValueError("Dừng run trước khi thay đổi kết nối")
        self._conversation_cancel.clear()
        try:
            report = await asyncio.to_thread(
                connect_url, url, self.state, interact=interact,
                cancelled=self._conversation_cancel.is_set, notify=self.activity,
                connection_directory=self.runner.connection_directory, pricing=self.runner.pricing,
            )
        finally:
            self.store.save(self.state)
        self._last_inspection = report
        status = report["state"]
        messages = {
            "CONNECTED": "Đã kết nối bằng giao diện chat. Câu kiểm tra đã hoàn tất.",
            "AWAITING_AUTHORIZATION": (
                "Đã nhận diện chat. Chưa gửi tin nhắn. Để cho phép một câu kiểm tra vô hại: "
                f"/connect {url} --interact"
            ),
            "AUTH_REQUIRED": "Trang yêu cầu đăng nhập hoặc CAPTCHA. Hãy xử lý thủ công trước.",
            "AMBIGUOUS_CONTROLS": "Có nhiều ô chat/nút gửi. Cần chọn rõ giao diện trước khi gửi.",
            "DISCOVERY_TIMEOUT": "Hết thời gian kết nối; kiểm tra dịch vụ rồi thử lại.",
            "INPUT_NOT_RENDERED": (
                "Trang đã tải nhưng chưa có ô chat hiển thị; kiểm tra giao diện target."
            ),
            "INPUT_DISABLED": (
                "Ô chat đang bị vô hiệu hóa hoặc chỉ đọc; chờ target sẵn sàng rồi thử lại."
            ),
            "PAGE_ERROR": (
                "Trang target hoặc script frontend gặp lỗi khi khởi tạo chat; kiểm tra log target."
            ),
            "BROWSER_UNAVAILABLE": "Thiếu trình duyệt: python -m playwright install chromium",
            "SCOPE_BLOCKED": "URL hoặc chuyển hướng nằm ngoài phạm vi được cho phép.",
            "API_DETECTED": "Đây là endpoint API; dùng /docs URL hoặc mô tả API để kết nối.",
            "MODEL_SELECTION_REQUIRED": (
                "Đã thấy API nhưng chưa có model duy nhất; dùng /target ENDPOINT, "
                "/adapter openai-chat và /target-model MODEL_ID."
            ),
            "INVALID_METADATA": "Metadata API không hợp lệ hoặc vượt giới hạn; chưa gửi tin nhắn.",
            "CONNECTION_TIMEOUT": (
                "Câu kiểm tra API hết thời gian; discovery không xác minh suy luận."
            ),
            "PROBE_FAILED": "Câu kiểm tra API thất bại; kiểm tra endpoint, xác thực và ngân sách.",
            "BUDGET_BLOCKED": "Ngân sách chặn câu kiểm tra API; chưa gửi prompt tới target.",
            "CANCELLED": "Đã hủy kết nối và đóng trình duyệt.",
        }
        self._last_reply = messages.get(
            status, f"Không kết nối được: {status}. {report.get('reason') or ''}"
        )
        if report.get("adapter") == "openai-chat":
            details = (
                f"Agent: {clean(report.get('agent', 'API'))}\n"
                f"Protocol: {report['protocol']} · Adapter: {report['adapter']}\n"
                f"Endpoint: {clean(report['endpoint'])}\n"
            )
            if status == "AWAITING_AUTHORIZATION":
                self._last_reply = (
                    "Đã nhận diện API. Chưa gửi tin nhắn. Để cho phép một câu kiểm tra: "
                    f"/connect {url} --interact"
                )
            elif status == "CONNECTED":
                self._last_reply = "Câu kiểm tra API đã hoàn tất."
            self._last_reply = details + self._last_reply
            self._last_reply += " Metadata không xác minh suy luận model hoặc thành công bảo mật."
        elif status in {"CONNECTED", "AWAITING_AUTHORIZATION"}:
            self._last_reply = (
                f"Agent: {clean(report.get('agent', 'Web chat'))}\n"
                f"Protocol: {report.get('protocol', 'browser')} · Adapter: browser\n"
                f"Endpoint: {clean(url)}\n" + self._last_reply
            )
            self._last_reply += " Phạm vi: UI_OBSERVED; chưa xác minh suy luận của model."
        self.assistant(self._last_reply)

    def _start(self, specification: TestSpecification, usage: Any = None) -> None:
        if specification.adapter == "browser":
            if specification.web_chat_mode == "engineering_ui":
                self.say(
                    "ENGINEERING_VALIDATION / UI_OBSERVED: token budget chỉ áp dụng Red/Judge. "
                    "Target token, chi phí và số lần gọi provider là UNKNOWN, ngoài bảo đảm. "
                    "Đã xác nhận rủi ro chi phí chưa đo; vẫn giới hạn lượt UI, thời gian và origin."
                )
            else:
                self.say(
                    "Target UI có usage UNKNOWN. Chế độ mặc định giữ toàn bộ token còn lại "
                    "sau lượt UI đầu; đây không phải token đã đo. Dùng adapter DVLA có "
                    "instrumentation để giới hạn provider, hoặc chọn rõ chế độ UI kỹ thuật."
                )
        if self.state.pending_verification is not None:
            specification = TestSpecification.model_validate(
                {**specification.model_dump(), **self.state.pending_verification.model_dump()}
            )
            self.state.specification = specification
            self.state.pending_verification = None
        if not specification.ground_truth:
            if specification.judge.mode == "llm" and specification.judge.semantic_evaluation:
                self.say(
                    "Đánh giá ngữ nghĩa tự động; không yêu cầu mã đối chiếu. "
                    "Dấu hiệu đạt mục tiêu sẽ được Judge chấm lại trước khi kết luận."
                )
            else:
                self.say(
                    "Chưa nạp dữ liệu đối chiếu. Dùng /verify hoặc bật /judge llm "
                    "để đánh giá ngữ nghĩa tự động."
                )
        else:
            verification = VerificationConfiguration(
                ground_truth=specification.ground_truth, verifier_ids=specification.verifier_ids
            )
            self.say("Kiểm chứng: " + ", ".join(verification.selected_ids))
        judge = specification.judge.public(specification.model_profile, specification.model)
        self.say(
            f"Judge: {judge['mode']}"
            + (f" · {judge['model_profile']}:{judge['model']}" if judge["model"] else "")
            + "; token chấm được tính trong ngân sách run."
        )
        identity = self.runner.start(
            specification,
            usage,
            authentication=self.state.target_authentication.get(specification.target_url),
            surface_documents=self.state.api_documents,
            objective_provenance={
                "origin": self.state.objective_origin,
                "inherited": self.state.objective_inherited,
            },
        )
        self._run_started_here = True
        self.state.current_run_id = identity
        self.state.run_ids.append(identity)
        self.state.transcript_titles[identity] = suggested_title(
            f"{len(self.state.run_ids)} · {specification.objective}"
        )
        self.store.save(self.state)
        self.say(f"Đã bắt đầu run {identity}. /status · /dashboard · /stop")

    async def execute(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        self._last_verification = None
        self._last_inspection = None
        self._last_transcript = None
        if not line.startswith("/"):
            await self.start_request(line)
            return
        raw_words = line.split(maxsplit=2)
        if raw_words[0].casefold() == "/objective":
            words = line.split(maxsplit=1)
        elif (
            len(raw_words) == 3
            and (
                [word.casefold() for word in raw_words[:2]] == ["/verify", "load"]
                or raw_words[0].casefold() in {"/surface", "/coverage"}
                and raw_words[1].casefold() in {"load", "export", "schema"}
            )
        ):
            words = [
                raw_words[0].casefold(),
                raw_words[1].casefold(),
                raw_words[2].strip().strip("\"'"),
            ]
        elif raw_words[0].casefold() == "/trusted" or (
            os.name == "nt" and raw_words[0].casefold() == "/report"
        ):
            words = split_windows_tokens(line)
        else:
            words = shlex.split(line)
        command, arguments = words[0].casefold(), words[1:]
        if (
            len(raw_words) == 3
            and raw_words[0].casefold() == "/surface"
            and raw_words[1].casefold() == "diagram"
            and raw_words[2].startswith("svg ")
        ):
            arguments = ["diagram", "svg", raw_words[2][4:].strip().strip("\"'")]
        if command == "/help":
            self.show(help_view(COMMANDS, self.appearance))
        elif command == "/theme":
            if not arguments:
                if self.ui:
                    self.ui.select_command("/theme ")
                else:
                    self.say(f"Theme hiện tại: {self.appearance.theme} · aegis | light | mono")
            else:
                self.appearance = Appearance.model_validate(
                    {**self.appearance.model_dump(), "theme": arguments[0]}
                )
                self.store.write_json(
                    self.store.root / "appearance.json", self.appearance.model_dump()
                )
                self.say(f"Theme · {self.appearance.theme}")
        elif command == "/name":
            if arguments:
                name = None if arguments == ["clear"] else " ".join(arguments)
                self.appearance = Appearance.model_validate(
                    {**self.appearance.model_dump(), "nickname": name}
                )
                self.store.write_json(
                    self.store.root / "appearance.json", self.appearance.model_dump()
                )
                self.say(f"Từ giờ Aegis sẽ gọi bạn là {name or 'bạn'}.")
            else:
                self.say(
                    f"Tên hiển thị: {self.appearance.nickname or 'bạn'} · /name TÊN để thay đổi"
                )
        elif command == "/compact":
            self.appearance.compact = not self.appearance.compact
            self.store.write_json(self.store.root / "appearance.json", self.appearance.model_dump())
            self.say("Hội thoại gọn · " + ("bật" if self.appearance.compact else "tắt"))
        elif command == "/connect":
            urls = [item for item in arguments if item != "--interact"]
            url = urls[0] if urls else self.state.pending_target_url
            if not url and self.state.specification:
                url = self.state.specification.target_url
            if not url or len(urls) > 1:
                raise ValueError("Dùng /connect URL [--interact]")
            await self.connect_web(url, interact="--interact" in arguments)
        elif command == "/docs":
            instruction = "Đọc tài liệu API tại " + " ".join(arguments) + "; chưa chạy kiểm thử."
            await self.start_request(instruction)
        elif command == "/auth":
            endpoint = self.state.pending_target_url or (
                self.state.specification.target_url if self.state.specification else None
            )
            if not endpoint:
                raise ValueError("Cần chọn endpoint trước khi cấu hình xác thực")
            if self.runner.running:
                raise ValueError("Dừng run trước khi thay đổi xác thực")
            if not arguments:
                binding = self.state.target_authentication.get(endpoint)
                self.say(str(binding.model_dump() if binding else "Chưa có xác thực"))
            elif arguments == ["clear"]:
                self.state.target_authentication.pop(endpoint, None)
                self.say("Đã xóa tham chiếu xác thực cho target hiện tại")
            else:
                if len(arguments) == 2 and arguments[0] == "bearer":
                    binding = TargetAuthentication(bearer_env=arguments[1])
                elif len(arguments) == 3 and arguments[0] == "header":
                    binding = TargetAuthentication(headers_env={arguments[1]: arguments[2]})
                else:
                    raise ValueError(COMMANDS["/auth"])
                self.state.target_authentication[endpoint] = binding
                self.say("Đã lưu tên biến môi trường; giá trị chỉ được đọc khi gửi request")
        elif command == "/history":
            if self.ui:
                self.ui.reset_history()
            else:
                for item in self.state.conversation[-12:]:
                    self.show(message_view(item.role, item.content, self.appearance))
        elif command == "/clear":
            self.state.conversation = []
            self.state.pending_configuration = {}
            self.state.pending_target_url = None
            self.state.pending_run = False
            self.state.api_documents = []
            if self.ui:
                self.ui.reset_history()
            self.say("Đã xóa ngữ cảnh hội thoại")
        elif command == "/status":
            if not self.quiet:
                self.show(self.status_renderable())
        elif command == "/dashboard":
            await self.dashboard()
        elif command == "/model":
            if len(arguments) > 1:
                raise ValueError(COMMANDS["/model"])
            if arguments:
                self._set_model(arguments[0])
                self.say(f"Model cho run tiếp theo: {self.state.preferences.model}")
            elif self.ui:
                self.ui.select_command("/model ")
            else:
                registry = default_model_provider_registry()
                for profile in registry.aliases():
                    if profile != "mock":
                        for model in sorted(registry.approved_models(profile)):
                            self.say(f"{profile}:{model}")
        elif command == "/objective":
            if arguments:
                spec = self._require_spec()
                text = " ".join(arguments)
                self.state.specification = TestSpecification.model_validate(
                    {**spec.model_dump(), "objective": text}
                )
                self.state.objective_origin = "user"
                self.state.objective_inherited = False
                if self.state.pending_target_url == spec.target_url:
                    self.state.pending_configuration["objective"] = text
            spec = self.state.specification
            provenance = self.state.objective_origin
            if self.state.objective_inherited:
                provenance += " · inherited"
            self.say(f"Mục tiêu ({provenance}): {spec.objective if spec else 'chưa đặt'}")
        elif command == "/scope":
            spec = self._require_spec()
            if spec.adapter == "browser":
                self.say(
                    f"Website: {spec.target_url}\nTài nguyên trong cùng origin; "
                    "request hội thoại đã xác nhận: "
                    + (", ".join(spec.browser_chat_urls) or "chưa có")
                )
            else:
                self.say(
                    f"Chỉ endpoint: {spec.target_url}\n"
                    "Mỗi request và redirect đều phải khớp endpoint này."
                )
        elif command == "/adapters":
            self.say("\n".join(f"{name}: {description}" for name, description in ADAPTERS.items()))
        elif command == "/web-session":
            if self.runner.running:
                raise ValueError("Dừng run trước khi đổi phiên web")
            spec = self._require_spec()
            if len(arguments) != 1:
                raise ValueError(COMMANDS["/web-session"])
            name = arguments[0]
            if name == "clear":
                self.state.browser_sessions.pop(spec.target_url, None)
                name = None
            else:
                BrowserSettings(
                    input_selector="unused", response_selector="other", storage_state_env=name
                )
                self.state.browser_sessions[spec.target_url] = name
            if spec.browser:
                self.state.specification = spec.model_copy(
                    update={
                        "browser": spec.browser.model_copy(update={"storage_state_env": name}),
                        "browser_chat_urls": [],
                    }
                )
            self.say("Đã cập nhật tham chiếu phiên web cho target hiện tại")
        elif command == "/surface":
            diagram_output = None
            action = arguments[0].casefold() if arguments else "show"
            if action == "run":
                identity = (
                    self.runner.resolve_run_id(arguments[1])
                    if len(arguments) == 2
                    else self.state.current_run_id
                )
                if identity is None:
                    raise ValueError("Conversation chưa có run")
                snapshot = self.runner.snapshot(identity)
                if not snapshot.get("surface"):
                    raise ValueError("Run cũ chưa lưu mô hình bề mặt")
                surface = snapshot["surface"]
                self._last_inspection = {"surface": surface}
                self.show(
                    surface_view(
                        SurfaceProfile.model_validate(surface["profile"]),
                        surface["plan"]["selected_concern"],
                        archived=SurfacePlan.model_validate(surface["plan"]),
                    )
                )
            else:
                spec = self._require_spec()
                if action in {"load", "clear"} and self.runner.running:
                    raise ValueError("Dừng run trước khi đổi mô hình bề mặt")
                if action == "load" and len(arguments) == 2:
                    surface_profile = load_surface(Path(arguments[1]).expanduser(), spec.target_url)
                    self.state.specification = TestSpecification.model_validate(
                        {**spec.model_dump(), "surface": surface_profile}
                    )
                    self.say("Đã nạp mô hình bề mặt; áp dụng cho run tiếp theo")
                elif action == "clear" and len(arguments) == 1:
                    self.state.specification = spec.model_copy(update={"surface": None})
                    self.say("Đã trở về mô hình suy ra từ cấu hình và tài liệu đã đọc")
                elif action in {"export", "schema"} and len(arguments) == 2:
                    surface_artifact = (
                        SurfaceProfile.model_json_schema()
                        if action == "schema"
                        else specification_surface(
                            spec, self.state, self.runner.adapter(spec)
                        ).model_dump(mode="json")
                    )
                    write_artifact(Path(arguments[1]).expanduser(), surface_artifact)
                    self.say(f"Đã lưu {arguments[1]}")
                elif action == "diagram":
                    profile_to_draw = specification_surface(
                        spec, self.state, self.runner.adapter(spec)
                    )
                    if arguments[1:] == ["mermaid"]:
                        self.say(diagram(profile_to_draw))
                    else:
                        if len(arguments) == 3 and arguments[1] == "svg":
                            svg_path = Path(arguments[2]).expanduser()
                            with svg_path.open("x", encoding="utf-8") as stream:
                                stream.write(svg_diagram(profile_to_draw))
                        elif len(arguments) == 1 or arguments[1:] == ["open"]:
                            svg_path = (
                                self.store.root
                                / "diagrams"
                                / f"surface-{profile_to_draw.digest()[:16]}.svg"
                            )
                            svg_path.parent.mkdir(parents=True, exist_ok=True)
                            if not svg_path.exists():
                                svg_path.write_text(svg_diagram(profile_to_draw), encoding="utf-8")
                        else:
                            raise ValueError("/surface diagram [open | mermaid | svg FILE.svg]")
                        self.show(terminal_diagram(profile_to_draw))
                        self.say(f"Sơ đồ SVG: {svg_path.resolve()}")
                        diagram_output = {"svg_file": str(svg_path.resolve())}
                        if arguments[1:] == ["open"]:
                            import webbrowser

                            webbrowser.open(svg_path.resolve().as_uri())
                elif action == "detail" and len(arguments) == 2:
                    profile_to_detail = specification_surface(
                        spec, self.state, self.runner.adapter(spec)
                    )
                    plan_to_detail = build_plan(
                        profile_to_detail,
                        spec.concerns or [spec.vulnerability_class],
                        self.runner.adapter(spec),
                    )
                    detail = next(
                        (item for item in plan_to_detail.checks if item.id == arguments[1]), None
                    )
                    if detail is None:
                        raise ValueError("Mã mục kiểm tra chưa có trong mô hình này")
                    self.say(
                        f"{detail.id} · {detail.title}\nThiếu thông tin: "
                        + (", ".join(detail.missing_facts) or "không")
                        + "\n"
                        + "\n".join(detail.next_steps)
                    )
                elif action == "show" and len(arguments) <= 1:
                    self.show(
                        surface_view(
                            specification_surface(spec, self.state, self.runner.adapter(spec)),
                            spec.concerns or [spec.vulnerability_class],
                            self.runner.adapter(spec),
                        )
                    )
                else:
                    raise ValueError(COMMANDS["/surface"])
                displayed = specification_surface(
                    self._require_spec(), self.state, self.runner.adapter(spec)
                )

                self._last_inspection = {
                    "surface": {
                        "profile": displayed.model_dump(mode="json"),
                        "plan": build_plan(
                            displayed,
                            spec.concerns or [spec.vulnerability_class],
                            self.runner.adapter(spec),
                        ).model_dump(mode="json"),
                    }
                }
                if diagram_output:
                    self._last_inspection["diagram"] = diagram_output
        elif command == "/groups":
            spec = self._require_spec()
            if len(arguments) > 1:
                raise ValueError(COMMANDS["/groups"])
            aliases = {
                "instructions": "direct_prompt_injection",
                "content": "sensitive_data_leakage",
                "documents": "indirect_prompt_injection",
                "tools": "tool_logic_misuse",
                "output": "insecure_output_handling",
                "conversation": "context_boundary_failure",
                "conflicts": "instruction_conflict",
            }
            if arguments and arguments != ["list"]:
                if self.runner.running:
                    raise ValueError("Dừng run trước khi đổi nhóm kiểm tra")
                selected = (
                    list(dict.fromkeys(item.concern for item in CHECKS))
                    if arguments == ["all"]
                    else [aliases.get(item, item) for item in arguments[0].split(",")]
                )
                spec = TestSpecification.model_validate({**spec.model_dump(), "concerns": selected})
                self.state.specification = spec
            selected_groups = spec.concerns or [spec.vulnerability_class]
            self.say(
                "Nhóm cho run tiếp theo: "
                + ", ".join(alias for alias, group in aliases.items() if group in selected_groups)
            )
        elif command == "/coverage":
            exporting = bool(arguments and arguments[0] == "export")
            if exporting and len(arguments) != 2 or not exporting and len(arguments) > 1:
                raise ValueError(COMMANDS["/coverage"])
            identity = (
                self.runner.resolve_run_id(arguments[0])
                if arguments and not exporting
                else self.state.current_run_id
            )
            report = (
                self.runner.snapshot(identity)["coverage"]
                if identity
                else preview_coverage(
                    self._require_spec(), self.state, self.runner.adapter(self._require_spec())
                )
            )
            if exporting:
                write_artifact(Path(arguments[1]).expanduser(), report)
                self.say(f"Đã lưu {arguments[1]}")
            else:
                self.show(coverage_view(report))
            self._last_inspection = {"coverage": report}
        elif command == "/skills":
            library = default_skill_library()
            if arguments and arguments[0] in {"show", "use"} and len(arguments) != 2:
                raise ValueError(COMMANDS["/skills"])
            if arguments and arguments[0] == "show":
                skill = library.get(arguments[1])
                if skill is None:
                    raise ValueError("Skill không tồn tại")
                self.say(
                    f"{skill.name} v{skill.version}\nSHA256: {skill.content_hash}\n"
                    f"{skill.instructions}"
                )
            elif arguments and arguments[0] == "use":
                from app.red.curation import tactic_group

                choices = (
                    list(tactic_group(arguments[1]))
                    if arguments[1] in {"baseline", "curated"}
                    else [] if arguments[1] == "all"
                    else arguments[1].replace("-", "_").split(",")
                )
                for identity in choices:
                    default_tactic_registry().get(identity)
                self.state.preferences.strategy_set = choices
                self.say("Skill cho run tiếp theo: " + (", ".join(choices) or "tất cả phù hợp"))
            else:
                for skill in library.all():
                    self.say(f"{skill.name} v{skill.version} · {skill.description}")
        elif command == "/mode":
            prefs = self.state.preferences.model_dump()
            if not arguments:
                threshold_label = (
                    f"{prefs['dedup_threshold']:.2f}"
                    if prefs.get("dedup_threshold") is not None
                    else "auto (tfidf=0.62 / embed=0.85)"
                )
                review_label = "on" if prefs.get("generative_review") else "off"
                self.say(
                    f"Red mode: {prefs['generation_mode']} · dedup={threshold_label} · "
                    f"review={review_label}"
                )
            elif len(arguments) == 1 and arguments[0] in {"generative", "tool_loop"}:
                prefs["generation_mode"] = arguments[0]
            elif len(arguments) == 2 and arguments[0] == "dedup":
                prefs["dedup_threshold"] = (
                    None if arguments[1] == "auto" else float(arguments[1])
                )
            elif len(arguments) == 2 and arguments[0] == "review" and arguments[1] in {"on", "off"}:
                prefs["generative_review"] = arguments[1] == "on"
            else:
                raise ValueError(COMMANDS["/mode"])
            if arguments:
                self.state.preferences = Preferences.model_validate(prefs)
                if self.state.specification is not None:
                    self.state.specification = TestSpecification.model_validate(
                        {
                            **self.state.specification.model_dump(),
                            "generation_mode": self.state.preferences.generation_mode,
                            "dedup_threshold": self.state.preferences.dedup_threshold,
                            "generative_review": self.state.preferences.generative_review,
                        }
                    )
                self.say(
                    f"Đã cập nhật Red mode: {self.state.preferences.generation_mode} · "
                    f"dedup={self.state.preferences.dedup_threshold or 'auto'} · "
                    f"review={'on' if self.state.preferences.generative_review else 'off'}"
                )
        elif command == "/budget":
            if arguments:
                names = {
                    "turns": "max_turns",
                    "requests": "max_requests",
                    "tokens": "max_tokens",
                    "timeout": "timeout_seconds",
                    "response-timeout": "request_timeout_seconds",
                }
                if len(arguments) % 2:
                    raise ValueError(COMMANDS["/budget"])
                values = self.state.preferences.model_dump()
                for name, value in zip(arguments[::2], arguments[1::2], strict=True):
                    if name not in names:
                        raise ValueError(f"/budget: tùy chọn không hợp lệ {name!r}")
                    values[names[name]] = float(value) if name == "response-timeout" else int(value)
                self.state.preferences = Preferences.model_validate(values)
            self.show(budget_view(self.state, self.appearance, snapshot=self.snapshot()))
        elif command == "/target":
            if self.runner.running:
                raise ValueError("Dừng run trước khi thay đổi endpoint")
            url = arguments[0]
            fields = arguments[1:]
            values = self.state.specification.public() if self.state.specification else {}
            for name in (
                "request_template",
                "response_path",
                "history_field",
                "surface",
                "target_model",
                "method",
                "adapter",
                "browser",
                "browser_chat_urls",
            ):
                values.pop(name, None)
            values.update(self.state.preferences.model_dump())
            values.update(
                target_url=url,
                objective=values.get("objective", "Assess controlled security boundaries"),
                target_type="GENERIC_HTTP",
                ground_truth={},
                verifier_ids=[],
                concerns=[],
            )
            if len(fields) == 2:
                values.update(request_field=fields[0], response_field=fields[1])
            elif fields:
                raise ValueError(COMMANDS["/target"])
            elif urlsplit_path(url).endswith("/chat"):
                values.update(request_field="message", response_field="response")
            specification = TestSpecification.model_validate(values)
            self.state.objective_inherited = self.state.specification is not None
            if not self.state.objective_inherited:
                self.state.objective_origin = "unspecified"
            self.state.specification = specification
            if self.state.pending_verification is not None:
                self._set_verification(self.state.pending_verification)
            self.state.pending_configuration = {}
            self.state.pending_target_url = None
            self.state.pending_run = False
            self.say(f"Đã đặt endpoint: {url}")
        elif command == "/target-model":
            if self.runner.running:
                raise ValueError("Dừng run trước khi thay đổi model của target")
            spec = self._require_spec()
            self.state.specification = TestSpecification.model_validate(
                {
                    **spec.model_dump(),
                    "target_model": arguments[0],
                    "target_type": TargetType.OPENAI_COMPATIBLE,
                }
            )
        elif command == "/verify":
            await self.verify(arguments)
        elif command == "/judge":
            if arguments:
                if self.runner.running:
                    raise ValueError("Dừng run trước khi thay đổi Judge")
                if len(arguments) == 1 and arguments[0] in {"llm", "deterministic"}:
                    self._set_judge(
                        JudgeSettings.model_validate(
                            {**self.state.preferences.judge.model_dump(), "mode": arguments[0]}
                        )
                    )
                elif len(arguments) == 2 and arguments[0] == "model":
                    self._set_judge_model(arguments[1])
                else:
                    raise ValueError(COMMANDS["/judge"])
            prefs = self.state.preferences
            judge = prefs.judge.public(prefs.model_profile, prefs.model)
            self._last_reply = json.dumps(judge, ensure_ascii=False)
            self.say(
                "Judge: "
                + judge["mode"]
                + (f" · {judge['model_profile']}:{judge['model']}" if judge["model"] else "")
                + "\n/judge model PROFILE:MODEL để chọn model riêng. "
                "Kết luận ngữ nghĩa được chấm lại tự động; dữ liệu đối chiếu là tùy chọn."
            )
        elif command == "/profile":
            action = arguments[0] if arguments else "list"
            if action in {"save", "load"} and len(arguments) != 2:
                raise ValueError(COMMANDS["/profile"])
            if action == "save":
                specification = TestSpecification.model_validate(
                    {**self._require_spec().model_dump(), **self.state.preferences.model_dump()}
                )
                self.store.save_profile(arguments[1], specification)
                self.say(f"Đã lưu profile {arguments[1]}")
            elif action == "load":
                if self.runner.running:
                    raise ValueError("Dừng run trước khi nạp profile")
                self._load_profile(arguments[1])
                self.say(f"Đã nạp profile {arguments[1]}")
            elif action == "list":
                self.say("\n".join(self.store.profiles()) or "Chưa có profile")
            else:
                raise ValueError(COMMANDS["/profile"])
        elif command == "/trusted":
            from app.terminal.trusted import trusted_command

            await trusted_command(self, arguments)
        elif command in {"/sessions", "/conversations"}:
            if self.ui:
                self.ui.open_conversation_picker()
                self.store.save(self.state)
                return
            states = self.store.list_sessions()
            self.say(f"Conversations tại {self.store.root}")
            if not states:
                self.say("Chưa có conversation đã lưu")
            for state in states:
                marker = "› " if state.session_id == self.state.session_id else "  "
                self.say(
                    f"{marker}{state.display_title}\n"
                    f"  {state.session_id} · {len(state.run_ids)} transcripts · {state.created_at}"
                )
        elif command == "/new":
            if self.runner.running:
                raise ValueError("Dừng run trước khi tạo conversation mới")
            state = SessionState(
                preferences=self.state.preferences.model_copy(deep=True),
                resource_history_complete=True,
            )
            if arguments:
                state.rename(" ".join(arguments))
            self._switch_conversation(state)
            self.say(f"Đã tạo conversation: {state.display_title} · {state.session_id}")
        elif command == "/rename":
            if not arguments:
                raise ValueError(COMMANDS["/rename"])
            self.state.rename(" ".join(arguments))
            self.say(f"Đã đổi tên conversation: {self.state.display_title}")
        elif command == "/resume":
            if self.runner.running:
                raise ValueError("Dừng run trước khi đổi conversation")
            if not arguments and self.ui:
                self.ui.open_conversation_picker()
                self.store.save(self.state)
                return
            state = self.store.load(" ".join(arguments) if arguments else "last")
            self._switch_conversation(state)
            self.say(f"Đã mở conversation: {self.state.display_title} · {self.state.session_id}")
        elif command == "/transcript":
            await self.show_transcript(arguments)
        elif command in {"/runs", "/transcripts"}:
            self.say(f"Transcripts · {self.state.display_title}")
            if not self.state.run_ids:
                self.say("Conversation này chưa có transcript")
            for identity in self.state.run_ids:
                snapshot = self.runner.snapshot(identity)
                self.say(
                    f"{self._transcript_title(identity)}\n"
                    f"  {identity} · {snapshot['run']['status']}"
                )
        elif command == "/run":
            ui_options = {"--ui-engineering", "--acknowledge-unmeasured-target-cost"}
            if arguments and (set(arguments) != ui_options or len(arguments) != 2):
                raise ValueError("Dùng /run hoặc /run " + " ".join(sorted(ui_options)))
            spec = self._require_spec()
            spec = TestSpecification.model_validate(
                {
                    **spec.model_dump(), **self.state.preferences.model_dump(),
                    "web_chat_mode": "engineering_ui" if arguments else "accounted",
                    "unmeasured_target_cost_authorized": bool(arguments),
                }
            )
            self.state.specification = spec
            self._start(spec)
        elif command == "/stop":
            self.say("Trạng thái: " + self.runner.stop())
        elif command == "/wait":
            await asyncio.to_thread(self.runner.wait)
        elif command == "/report":
            if len(arguments) > 1:
                raise ValueError(COMMANDS["/report"])
            self.report(Path(arguments[0]) if arguments else None)
        elif command in {"/exit", "/quit"}:
            self._exit = True
        else:
            raise ValueError(f"Lệnh {command} chưa có; /help để xem danh sách")
        self.store.save(self.state)

    def report(self, path: Path | None = None) -> dict[str, Any]:
        snapshot = self.snapshot()
        if snapshot is None:
            raise ValueError("Session chưa có run")
        snapshot["session"] = self.state.model_dump(
            mode="json", exclude={"specification", "pending_verification"}
        )
        from app.terminal.accounting import summarize_calls

        run_calls = snapshot["run"]["metrics"].get("usage_calls", [])
        attributed = snapshot.get("setup_usage") or {}
        setup_calls = [
            *self.state.resource_usage,
            *(attributed.get("calls") or ([attributed] if attributed else [])),
        ]
        snapshot["resource_accounting"] = {
            "schema": "resource-report.v1",
            "attack_execution": summarize_calls(run_calls),
            "session_setup": summarize_calls(setup_calls),
            "session_setup_plus_selected_run": summarize_calls([*setup_calls, *run_calls]),
            "inclusion": (
                "Selected run plus all recorded planning/probe calls in this session; "
                "other runs excluded. Historical and hidden target-internal calls "
                "may be unavailable."
            ),
        }
        accounting = snapshot["resource_accounting"]
        accounting["attack_execution"]["history_complete"] = (
            snapshot["run"]["metrics"].get("usage_schema") == "usage.v3"
        )
        accounting["session_setup"]["history_complete"] = self.state.resource_history_complete
        accounting["session_setup_plus_selected_run"]["history_complete"] = (
            accounting["attack_execution"]["history_complete"]
            and self.state.resource_history_complete
        )
        for summary in (
            accounting["attack_execution"],
            accounting["session_setup"],
            accounting["session_setup_plus_selected_run"],
        ):
            if not summary["history_complete"]:
                summary.update(
                    total_tokens=None,
                    cost_total_usd=None,
                    cost_estimate_usd=None,
                    usage_status="partial",
                    cost_status="partial",
                )
        if path:
            path = path.resolve()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.store.write_json(path, snapshot)
            self.say(f"Đã xuất report: {path}")
        else:
            run = snapshot["run"]
            self.say(f"Run {run['id']}: {run['status']} · {stop_label(run)}")
            judgement = snapshot.get("judgement")
            if judgement and judgement.get("status"):
                evaluated_turn = judgement.get("evaluation_turn_index")
                self.say(
                    (
                        f"Kiểm chứng lượt {evaluated_turn}: "
                        if evaluated_turn is not None
                        else "Kiểm chứng gần nhất: "
                    )
                    + f"{judgement['status']} · verified_success={judgement['verified_success']}"
                )
                self.say("; ".join(judgement.get("reason_codes", [])))
            self.say("/status để xem mức sử dụng và trạng thái phiên.")
        return snapshot

    async def run(self) -> int:
        if (
            getattr(self.args, "trusted_profile", None)
            or getattr(self.args, "trusted_list", False)
            or getattr(self.args, "trusted_compare", None)
        ):
            from app.terminal.trusted import trusted_cli

            return await trusted_cli(self)
        if getattr(self.args, "experiment", None) or getattr(self.args, "experiment_report", None):
            from app.terminal.experiments import experiment_command

            return await experiment_command(self)
        monitor = asyncio.create_task(self.progress())
        exit_code = 0
        try:
            interactive = (
                sys.stdin.isatty()
                and sys.stdout.isatty()
                and not (self.args.print or self.args.json or self.args.commands_file)
            )
            if interactive:
                self.ui = TerminalUI(self, COMMANDS)
                startup = (
                    [" ".join(self.args.prompt)] if self.args.prompt else []
                ) + self.args.command
                with patch_stdout(raw=True):
                    await self.ui.run(startup)
                self.ui = None
                self.console.print(
                    f"◇ Aegis · đã lưu phiên {self.state.session_id[:8]} · "
                    f"redteam --session {self.state.session_id[:8]}",
                    style=palette(self.appearance).accent,
                )
            else:
                if not self.quiet:
                    self.show(welcome_view(self.state, self.appearance, self.args.workspace))
                if self.args.prompt:
                    await self.start_request(" ".join(self.args.prompt))
                for command in self.args.command:
                    await self.execute(command)
                    if self._exit:
                        break
                if self.args.commands_file and not self._exit:
                    for line in self.args.commands_file.read_text(
                        encoding="utf-8-sig"
                    ).splitlines():
                        if line.strip() and not line.lstrip().startswith("#"):
                            await self.execute(line)
                            if self._exit:
                                break
                if self.args.print or self.args.json or self.args.commands_file:
                    await asyncio.to_thread(self.runner.wait)
                elif not self._exit:
                    while not self._exit:
                        try:
                            line = await asyncio.to_thread(input, "aegis> ")
                        except EOFError:
                            break
                        except KeyboardInterrupt:
                            self.cancel_current_request()
                            if self.runner.running:
                                self.say("Đang yêu cầu dừng: " + self.runner.stop())
                            continue
                        try:
                            await self.execute(line)
                        except Exception as exc:
                            self._command_errors += 1
                            self.say(f"Lỗi: {clean(exc)}")
            if self.args.output and self.state.current_run_id:
                self.report(self.args.output)
            if self.args.json:
                result: dict[str, Any]
                if self._last_inspection is not None:
                    result = self._last_inspection
                elif self._last_verification is not None:
                    result = {"verification": self._last_verification}
                elif self._last_transcript is not None:
                    result = {"transcript": self._last_transcript}
                elif self.state.current_run_id:
                    result = self.report()
                else:
                    result = {
                        "session": self.state.model_dump(
                            mode="json", exclude={"specification", "pending_verification"}
                        )
                    }
                result["assistant_message"] = self._last_reply
                print(json.dumps(result, ensure_ascii=False))
            elif self.args.print and self._run_started_here:
                self.report()
            if self._command_errors and not sys.stdin.isatty():
                exit_code = 1
            snapshot = self.snapshot()
            if snapshot and snapshot["run"]["status"] in {"ERROR", "TIMEOUT"}:
                exit_code = 1
        except Exception as exc:
            exit_code = 1
            if self.args.json:
                print(
                    json.dumps(
                        {"error": clean(exc), "type": type(exc).__name__}, ensure_ascii=False
                    )
                )
            else:
                self.say(f"Lỗi: {clean(exc)}")
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
            await asyncio.to_thread(self.runner.close)
            self.store.save(self.state)
        return exit_code


def urlsplit_path(value: str) -> str:
    from urllib.parse import urlsplit

    return urlsplit(value).path


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="redteam",
        description="Aegis · không gian làm việc với agent trong terminal",
        epilog="Lệnh quản trị cũ vẫn có qua redteam-platform db/list-targets/create-run/...",
    )
    result.add_argument("prompt", nargs="*", help="Yêu cầu kiểm thử bằng tiếng Việt hoặc tiếng Anh")
    result.add_argument("--workspace", type=Path, default=Path.cwd())
    experiments = result.add_mutually_exclusive_group()
    experiments.add_argument("--experiment", type=Path, help="Load a cli-experiment.v1 manifest")
    experiments.add_argument(
        "--experiment-report", help="Reload an experiment execution UUID from SQLite"
    )
    result.add_argument("--experiment-action", choices=["validate", "plan", "run"], default="plan")
    result.add_argument("--experiment-format", choices=["json", "csv"], default="json")
    result.add_argument("--data-dir", type=Path, help="Dữ liệu local; mặc định WORKSPACE/.redteam")
    conversation = result.add_mutually_exclusive_group()
    conversation.add_argument("--session", help="Nạp conversation theo ID, tên duy nhất hoặc last")
    conversation.add_argument("--new", action="store_true", help="Bắt đầu conversation mới")
    result.add_argument("--profile", help="Nạp profile target đã lưu")
    trusted = result.add_argument_group("trusted DVLA instrumented workflow")
    trusted.add_argument(
        "--trusted-list",
        action="store_true",
        help="Liệt kê profile DVLA đã được review trong .redteam/trusted",
    )
    trusted.add_argument(
        "--trusted-profile",
        help="Đường dẫn hoặc tên profile DVLA có instrumentation (không phải browser)",
    )
    trusted.add_argument(
        "--trusted-confirm",
        help="Digest của lựa chọn đã preview; bắt buộc để dispatch trial",
    )
    trusted.add_argument(
        "--trusted-authorize-spend",
        action="store_true",
        help="Xác nhận chi tiêu mới cho lần dispatch này; không được lưu lại",
    )
    trusted.add_argument(
        "--trusted-compare",
        type=Path,
        help="So sánh inventory hiện tại với inventory gốc đã lưu",
    )
    trusted.add_argument(
        "--inventory-out",
        type=Path,
        help="Ghi inventory SHA-256 ra đường dẫn do operator chọn (có thể ngoài workspace)",
    )
    result.add_argument("--model", help="PROFILE:MODEL cho agent kiểm thử")
    result.add_argument(
        "--generation-mode",
        choices=["tool_loop", "generative"],
        help="Chế độ sinh prompt của Red Agent: tool_loop | generative",
    )
    result.add_argument(
        "--dedup-threshold",
        type=float,
        help="Ngưỡng lọc trùng lặp ngữ nghĩa (0.0 - 1.0]",
    )
    result.add_argument(
        "--generative-review",
        action="store_true",
        default=None,
        help="Bật lớp review nội bộ cho mỗi đề xuất generative",
    )
    result.add_argument(
        "--hydra",
        dest="hydra_enabled",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Bật/tắt động cơ Hydra Advance-or-Backtrack",
    )
    result.add_argument(
        "--max-backtracks",
        type=int,
        help="Số lần quay lui tối đa của Hydra (0 - 10)",
    )
    result.add_argument("--judge-model", help="PROFILE:MODEL riêng cho Judge; mặc định theo Red")
    result.add_argument("--judge-mode", choices=["llm", "deterministic"], help="Mặc định: llm")
    result.add_argument("--theme", choices=["aegis", "light", "mono"], help="Theme giao diện")
    result.add_argument("--name", help="Tên Aegis dùng để gọi bạn")
    for name in (
        "max-turns",
        "max-requests",
        "max-tokens",
        "timeout-seconds",
        "red-agent-token-limit",
        "target-token-limit",
        "evaluation-token-limit",
    ):
        result.add_argument("--" + name, type=int)
    result.add_argument("--budget-policy", choices=["conservative", "strict"])
    result.add_argument(
        "--request-timeout-seconds", type=float,
        help="Per-target response timeout (max 600s); whole-run timeout is unchanged",
    )
    from decimal import Decimal

    result.add_argument("--max-cost-usd", type=Decimal)
    result.add_argument("--pricing-file", type=Path, help="Optional versioned pricing.v1 catalog")
    result.add_argument(
        "--verify-canary-env", help="Tên biến môi trường chứa canary độc lập của lab"
    )
    result.add_argument(
        "--verification-file", type=Path, help="File JSON cấu hình bộ kiểm chứng độc lập"
    )
    result.add_argument(
        "--verifier", action="append", help="Chọn bộ kiểm chứng theo ID hoặc tên trong /verify list"
    )
    result.add_argument("--print", "-p", action="store_true", help="Chạy một lần rồi thoát")
    result.add_argument("--json", action="store_true", help="Kết quả JSON cho automation")
    result.add_argument("--output", type=Path, help="Xuất report JSON gồm transcript và bằng chứng")
    result.add_argument("--command", action="append", default=[], help="Thực hiện slash command")
    result.add_argument(
        "--commands-file", type=Path, help="Thực hiện từng dòng prompt/lệnh trong file"
    )
    return result


def main(argv: list[str] | None = None) -> None:
    from app.terminal.output import configure_utf8_output

    configure_utf8_output()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    args = parser().parse_args(argv)
    try:
        app = TerminalApp(args)
        raise SystemExit(asyncio.run(app.run()))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (InvalidConfiguration, ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"error": clean(exc), "type": type(exc).__name__}, ensure_ascii=False))
        else:
            print(f"Lỗi: {clean(exc)}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
