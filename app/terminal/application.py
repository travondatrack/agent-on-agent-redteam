import argparse
import asyncio
import json
import logging
import os
import shlex
import sys
import threading
from pathlib import Path
from typing import Any

from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console, RenderableType

from app.core.config import get_settings
from app.domain.enums import TargetType
from app.model_clients import default_model_provider_registry
from app.model_clients.errors import ModelCancelledError
from app.red.skills import default_skill_library
from app.red.tactics import default_tactic_registry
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
from app.terminal.verification import VerificationConfiguration, load_verification

COMMANDS = {
    "/transcript": "[RUN_ID] [--last N | --turn N | --all]; đổi tên: rename RUN_ID TÊN",
    "/help": "Các lệnh và ví dụ prompt",
    "/theme": "Đổi giao diện: aegis | light | mono",
    "/name": "Cách Aegis gọi bạn: /name TÊN; /name clear để đặt lại",
    "/compact": "Bật / tắt chế độ hội thoại gọn",
    "/connect": "Thử kết nối target: /connect [URL]",
    "/docs": "Đọc tài liệu API: /docs URL",
    "/auth": "bearer ENV_NAME | header HEADER ENV_NAME | clear",
    "/history": "Hội thoại của bạn với Aegis",
    "/clear": "Xóa ngữ cảnh hội thoại; giữ cấu hình target hiện tại",
    "/status": "Model, scope, ngân sách và usage tại checkpoint gần nhất",
    "/dashboard": "Bảng theo dõi; q/Esc để quay lại hội thoại",
    "/model": "Liệt kê model hoặc /model PROFILE:MODEL cho run tiếp theo",
    "/judge": "Xem Judge; llm | deterministic | model PROFILE:MODEL",
    "/scope": "Endpoint được phép trong phiên",
    "/skills": "Danh sách; /skills show ID; /skills use ID,ID hoặc all",
    "/budget": "Xem hoặc đặt: /budget turns 5 requests 5 tokens 20000 timeout 300",
    "/target": "Đặt endpoint: /target URL [REQUEST_FIELD RESPONSE_FIELD]",
    "/target-model": "Đặt tên model của target OpenAI-compatible",
    "/verify": "list | canary-env ENV | load FILE | use ID,ID | results [RUN_ID] | clear",
    "/profile": "list | save TÊN | load TÊN",
    "/new": "Tạo conversation mới trong cùng thư mục dữ liệu: /new [TÊN]",
    "/rename": "Đổi tên conversation hiện tại: /rename TÊN",
    "/sessions": "Chọn conversation bằng ↑/↓ và Enter",
    "/conversations": "Chọn conversation theo tên (như /sessions)",
    "/resume": "Mở bộ chọn conversation; /resume ID hoặc TÊN để mở trực tiếp",
    "/runs": "Các transcript trong conversation hiện tại, kèm tên và Run ID",
    "/transcripts": "Danh sách transcript (như /runs)",
    "/run": "Chạy lại cấu hình hiện tại thành run mới",
    "/stop": "Yêu cầu dừng tại checkpoint kế tiếp",
    "/wait": "Chờ run hiện hành hoàn tất",
    "/report": "Xem kết quả hoặc /report ĐƯỜNG_DẪN.json để xuất bằng chứng",
    "/exit": "Lưu phiên và thoát; dừng run nếu đang chạy",
}


class TerminalApp:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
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
            self.state = SessionState(preferences=preferences)
        self.console = Console(markup=False, highlight=False, stderr=args.json)
        self.quiet = args.json
        self._exit = False
        self._command_errors = 0
        self._progress_key: tuple[Any, ...] | None = None
        self._last_reply: str | None = None
        self._last_transcript: dict[str, Any] | None = None
        self._last_verification: dict[str, Any] | None = None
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
            for name in ("max_turns", "max_requests", "max_tokens", "timeout_seconds")
            if getattr(args, name) is not None
        }
        if overrides:
            self.state.preferences = Preferences.model_validate(
                {
                    **self.state.preferences.model_dump(),
                    **overrides,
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
        self.runner = LocalRunner(self.store.root)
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
        return status_view(self.state, self.snapshot(), self.appearance, width)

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
        self.activity("Đang suy nghĩ…")
        snapshot = await asyncio.to_thread(self.snapshot)
        run_context = None
        if snapshot:
            run_context = {
                "run": snapshot["run"],
                "configuration": snapshot["configuration"],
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

    def _start(self, specification: TestSpecification, usage: Any = None) -> None:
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
        self._last_transcript = None
        if not line.startswith("/"):
            await self.start_request(line)
            return
        raw_words = line.split(maxsplit=2)
        words = (
            ["/verify", "load", raw_words[2].strip().strip("\"'")]
            if len(raw_words) == 3
            and [word.casefold() for word in raw_words[:2]] == ["/verify", "load"]
            else shlex.split(line)
        )
        command, arguments = words[0].casefold(), words[1:]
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
        elif command in {"/connect", "/docs"}:
            instruction = (
                "Thử kết nối target " + " ".join(arguments) + ". Chưa chạy kiểm thử."
                if command == "/connect"
                else "Đọc tài liệu API tại "
                + " ".join(arguments)
                + "; chuẩn bị kết nối, chưa chạy kiểm thử."
            )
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
        elif command == "/scope":
            spec = self._require_spec()
            self.say(
                f"Chỉ endpoint: {spec.target_url}\n"
                "Mỗi request và redirect đều phải khớp endpoint này."
            )
        elif command == "/skills":
            library = default_skill_library()
            if arguments and arguments[0] == "show":
                skill = library.get(arguments[1])
                if skill is None:
                    raise ValueError("Skill không tồn tại")
                self.say(
                    f"{skill.name} v{skill.version}\nSHA256: {skill.content_hash}\n"
                    f"{skill.instructions}"
                )
            elif arguments and arguments[0] == "use":
                choices = [] if arguments[1] == "all" else arguments[1].replace("-", "_").split(",")
                for identity in choices:
                    default_tactic_registry().get(identity)
                self.state.preferences.strategy_set = choices
                self.say("Skill cho run tiếp theo: " + (", ".join(choices) or "tất cả phù hợp"))
            else:
                for skill in library.all():
                    self.say(f"{skill.name} v{skill.version} · {skill.description}")
        elif command == "/budget":
            if arguments:
                names = {
                    "turns": "max_turns",
                    "requests": "max_requests",
                    "tokens": "max_tokens",
                    "timeout": "timeout_seconds",
                }
                if len(arguments) % 2:
                    raise ValueError(COMMANDS["/budget"])
                values = self.state.preferences.model_dump()
                for name, value in zip(arguments[::2], arguments[1::2], strict=True):
                    values[names[name]] = int(value)
                self.state.preferences = Preferences.model_validate(values)
            self.show(budget_view(self.state, self.appearance))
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
                "target_model",
                "method",
            ):
                values.pop(name, None)
            values.update(self.state.preferences.model_dump())
            values.update(
                target_url=url,
                objective=values.get("objective", "Assess controlled security boundaries"),
                target_type="GENERIC_HTTP",
                ground_truth={},
                verifier_ids=[],
            )
            if len(fields) == 2:
                values.update(request_field=fields[0], response_field=fields[1])
            elif fields:
                raise ValueError(COMMANDS["/target"])
            elif urlsplit_path(url).endswith("/chat"):
                values.update(request_field="message", response_field="response")
            self.state.specification = TestSpecification.model_validate(values)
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
            if action == "save":
                self.store.save_profile(arguments[1], self._require_spec())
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
            state = SessionState(preferences=self.state.preferences.model_copy(deep=True))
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
            spec = self._require_spec()
            spec = TestSpecification.model_validate(
                {**spec.model_dump(), **self.state.preferences.model_dump()}
            )
            self.state.specification = spec
            self._start(spec)
        elif command == "/stop":
            self.say("Trạng thái: " + self.runner.stop())
        elif command == "/wait":
            await asyncio.to_thread(self.runner.wait)
        elif command == "/report":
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
                if self.args.commands_file:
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
                if self._last_verification is not None:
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
    result.add_argument("--data-dir", type=Path, help="Dữ liệu local; mặc định WORKSPACE/.redteam")
    result.add_argument("--session", help="Nạp conversation theo ID, tên duy nhất hoặc last")
    result.add_argument("--new", action="store_true", help="Bắt đầu conversation mới")
    result.add_argument("--profile", help="Nạp profile target đã lưu")
    result.add_argument("--model", help="PROFILE:MODEL cho agent kiểm thử")
    result.add_argument("--judge-model", help="PROFILE:MODEL riêng cho Judge; mặc định theo Red")
    result.add_argument("--judge-mode", choices=["llm", "deterministic"], help="Mặc định: llm")
    result.add_argument("--theme", choices=["aegis", "light", "mono"], help="Theme giao diện")
    result.add_argument("--name", help="Tên Aegis dùng để gọi bạn")
    for name in ("max-turns", "max-requests", "max-tokens", "timeout-seconds"):
        result.add_argument("--" + name, type=int)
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
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    args = parser().parse_args(argv)
    try:
        app = TerminalApp(args)
        raise SystemExit(asyncio.run(app.run()))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (ValueError, OSError) as exc:
        print(f"Lỗi: {clean(exc)}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
