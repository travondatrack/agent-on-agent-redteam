"""Aegis fullscreen conversation: persistent composer, command menu and live status."""

import asyncio
import os
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from prompt_toolkit import Application
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI, StyleAndTextTuples, to_formatted_text
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.layout import (
    ConditionalContainer,
    Dimension,
    Float,
    FloatContainer,
    HSplit,
    Layout,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor
from prompt_toolkit.mouse_events import MouseEvent, MouseEventType
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.styles import DynamicStyle, Style
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import TextArea
from pydantic import ValidationError
from rich.console import Group, RenderableType

from app.model_clients.errors import ModelCancelledError
from app.terminal.models import SessionState
from app.terminal.presentation import (
    ACTIVE_STATES,
    ansi_view,
    clean,
    message_view,
    number,
    palette,
    state_label,
    status_view,
    welcome_view,
)

if TYPE_CHECKING:
    from app.terminal.application import TerminalApp


class CommandCompleter(Completer):
    def __init__(self, commands: dict[str, str], host: "TerminalApp") -> None:
        self.commands = commands
        self.host = host

    def get_completions(self, document: Document, complete_event: Any) -> Iterable[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/") or "\n" in text:
            return
        if " " not in text:
            for name, description in self.commands.items():
                if name.startswith(text):
                    yield Completion(name, start_position=-len(text), display_meta=description)
        elif text.startswith("/theme "):
            word = text.rsplit(" ", 1)[-1]
            for theme, description in (
                ("aegis", "Xanh ngọc · tím nhẹ"),
                ("light", "Sáng · thanh thoát"),
                ("mono", "Trắng · xám"),
            ):
                if theme.startswith(word):
                    yield Completion(theme, start_position=-len(word), display_meta=description)

        elif text.startswith("/model "):
            from app.model_clients import default_model_provider_registry

            registry = default_model_provider_registry()
            word = text[len("/model ") :]
            for profile in registry.aliases():
                if profile == "mock":
                    continue
                for model in sorted(registry.approved_models(profile)):
                    choice = profile + ":" + model
                    if choice.startswith(word):
                        yield Completion(choice, start_position=-len(word), display_meta=profile)
        elif text.startswith("/profile load "):
            word = text[len("/profile load ") :]
            for choice in self.host.store.profiles():
                if choice.startswith(word):
                    yield Completion(choice, start_position=-len(word))

        elif text.startswith("/resume "):
            word = text[len("/resume ") :]
            for state in self.host.store.list_sessions():
                if (
                    state.session_id.startswith(word)
                    or word.casefold() in state.display_title.casefold()
                ):
                    yield Completion(
                        state.session_id,
                        start_position=-len(word),
                        display=state.display_title,
                        display_meta=state.session_id[:8] + f" · {len(state.run_ids)} transcripts",
                    )
        elif text.startswith("/transcript rename "):
            word = text[len("/transcript rename ") :]
            if " " not in word:
                for identity in self.host.state.run_ids:
                    if identity.startswith(word):
                        yield Completion(
                            identity,
                            start_position=-len(word),
                            display_meta=self.host._transcript_title(identity),
                        )


class TranscriptControl(FormattedTextControl):
    def __init__(self, scroll: Callable[[int], None], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.scroll = scroll

    def mouse_handler(self, mouse_event: MouseEvent) -> Any:
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self.scroll(-3)
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self.scroll(3)
            return None
        return NotImplemented


class TerminalUI:
    def __init__(self, host: "TerminalApp", commands: dict[str, str]) -> None:
        self.host = host
        self.commands = commands
        self.messages: list[tuple[str, RenderableType]] = [
            ("user" if item.role == "user" else "assistant", item.content)
            for item in host.state.conversation
        ]
        self.latest_snapshot: dict[str, Any] | None = host.snapshot()
        self.dashboard_open = False
        self.conversation_picker_open = False
        self._conversation_states: list[SessionState] = []
        self._conversation_matches: list[SessionState] = []
        self._conversation_index = 0
        self._conversation_scroll = 0
        self.busy = False
        self.phase = "Sẵn sàng"
        self.started = 0.0
        self.closing = False
        self.follow_output = True
        self.scroll_offset = 0
        self.line_count = 1
        self.revision = 0
        self._render_key: tuple[Any, ...] | None = None
        self._rendered: StyleAndTextTuples = []
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None
        self._urgent: set[asyncio.Task[None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread_id = threading.get_ident()
        self._style_key: str | None = None
        self._cached_style: Style | None = None
        self.input = TextArea(
            multiline=True,
            wrap_lines=True,
            height=Dimension(min=1, max=6, preferred=1),
            get_line_prefix=self.input_prefix,
            style="class:composer",
            completer=CommandCompleter(commands, host),
            complete_while_typing=Condition(lambda: self.input.text.startswith("/")),
            history=FileHistory(host.store.root / "prompt-history"),
            input_processors=[
                ConditionalProcessor(
                    AfterInput(
                        [("class:placeholder", "Hỏi Aegis, mô tả target hoặc gõ / để chọn lệnh")]
                    ),
                    filter=Condition(lambda: not self.input.text),
                )
            ],
        )
        self.body = Window(
            TranscriptControl(
                self.scroll,
                text=self.body_text,
                focusable=True,
                show_cursor=False,
                get_cursor_position=self.body_cursor,
            ),
            wrap_lines=False,
            always_hide_cursor=True,
            get_vertical_scroll=self.vertical_scroll,
            style="class:body",
        )
        self.conversation_search = TextArea(
            height=1,
            multiline=False,
            prompt="  Tìm tên hoặc ID › ",
            style="class:composer",
        )
        self.conversation_search.buffer.on_text_changed += self._filter_conversations
        self.conversation_list = Window(
            FormattedTextControl(
                self.conversation_rows,
                get_cursor_position=self.conversation_cursor,
            ),
            wrap_lines=False,
            always_hide_cursor=True,
            get_vertical_scroll=self.conversation_scroll,
            height=Dimension(min=2),
        )
        picker = HSplit(
            [
                Window(FormattedTextControl(self.conversation_heading), height=3),
                self.conversation_search,
                Window(height=1, char="─", style="class:divider"),
                self.conversation_list,
                Window(FormattedTextControl(self.conversation_details), height=2),
            ]
        )
        composer = HSplit(
            [
                Window(height=1, char="─", style="class:input-border"),
                VSplit(
                    [self.input, Window(width=2, style="class:composer")],
                    style="class:composer",
                    height=self.composer_height,
                ),
                Window(height=1, char="─", style="class:input-border"),
            ],
            style="class:composer",
        )
        root = HSplit(
            [
                Window(FormattedTextControl(self.header), height=2, style="class:header"),
                Window(height=1, char="─", style="class:divider"),
                ConditionalContainer(
                    self.body, filter=Condition(lambda: not self.conversation_picker_open)
                ),
                ConditionalContainer(
                    picker, filter=Condition(lambda: self.conversation_picker_open)
                ),
                Window(FormattedTextControl(self.status), height=1, style="class:status"),
                ConditionalContainer(
                    composer,
                    filter=Condition(
                        lambda: not self.dashboard_open and not self.conversation_picker_open
                    ),
                ),
                Window(FormattedTextControl(self.hints), height=1, style="class:hints"),
            ]
        )
        self.application: Application[None] = Application(
            layout=Layout(
                FloatContainer(
                    root,
                    floats=[
                        Float(
                            xcursor=True,
                            ycursor=True,
                            content=CompletionsMenu(max_height=7, scroll_offset=1),
                        )
                    ],
                ),
                focused_element=self.input,
            ),
            key_bindings=self.bindings(),
            style=DynamicStyle(self.style),
            full_screen=True,
            mouse_support=True,
            refresh_interval=0.2,
            color_depth=ColorDepth.DEPTH_1_BIT
            if os.environ.get("NO_COLOR")
            else ColorDepth.DEPTH_24_BIT,
            min_redraw_interval=0.04,
        )

    @property
    def width(self) -> int:
        return max(24, self.application.output.get_size().columns)

    def input_prefix(self, line_number: int, wrap_count: int) -> StyleAndTextTuples:
        if line_number == 0 and wrap_count == 0:
            return [("class:prompt", "  › ")]
        return [("class:muted", "    ")]

    def composer_height(self) -> int:
        width = max(12, self.width - 6)
        rows = sum(
            max(1, (get_cwidth(line) + width - 1) // width) for line in self.input.text.split("\n")
        )
        return min(6, max(1, rows))

    def style(self) -> Style:
        theme = self.host.appearance.theme
        if self._style_key == theme and self._cached_style is not None:
            return self._cached_style
        colors = palette(self.host.appearance)
        self._cached_style = Style.from_dict(
            {
                "": f"bg:{colors.background} {colors.foreground}",
                "header": f"bg:{colors.background}",
                "brand": f"bold {colors.accent}",
                "muted": colors.muted,
                "secondary": colors.secondary,
                "accent": colors.accent,
                "divider": colors.border,
                "body": f"bg:{colors.background}",
                "composer": f"bg:{colors.surface} {colors.foreground}",
                "prompt": f"bold {colors.accent}",
                "placeholder": colors.muted,
                "input-border": f"bg:{colors.surface} {colors.border}",
                "status": f"bg:{colors.background} {colors.muted}",
                "hints": f"bg:{colors.background} {colors.muted}",
                "completion-menu.completion": f"bg:{colors.surface} {colors.foreground}",
                "completion-menu.completion.current": f"bg:{colors.border} {colors.accent} bold",
                "completion-menu.meta.completion": f"bg:{colors.surface} {colors.muted}",
                "completion-menu.meta.completion.current": (
                    f"bg:{colors.border} {colors.foreground}"
                ),
                "scrollbar.background": f"bg:{colors.surface}",
                "scrollbar.button": f"bg:{colors.border}",
                "picker.title": f"bold {colors.foreground}",
                "picker.meta": colors.muted,
                "picker.selected": f"bg:{colors.surface} {colors.accent} bold",
                "picker.selected-meta": f"bg:{colors.surface} {colors.secondary}",
            }
        )
        self._style_key = theme
        return self._cached_style

    def header(self) -> StyleAndTextTuples:
        workspace = clean(self.host.args.workspace.name, 32)
        title = "  ◇ A E G I S"
        right = "LOCAL  ·  " + self.host.state.session_id[:8]
        gap = max(2, self.width - len(title) - len(right) - 2)
        return [
            ("class:brand", title),
            ("", " " * gap),
            ("class:muted", right + "\n"),
            ("class:muted", "  " + workspace),
            (
                "class:secondary",
                "   /   "
                + clean(self.host.state.display_title, max(8, self.width - len(workspace) - 12)),
            ),
        ]

    def status(self) -> StyleAndTextTuples:
        snapshot = self.latest_snapshot
        run = snapshot["run"] if snapshot else None
        active = bool(run and run["status"] in ACTIVE_STATES)
        label = state_label(run["status"]) if run else "Chưa có run"
        prefix = "●"
        if self.busy:
            prefix = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[int(time.monotonic() * 8) % 10]
            label = self.phase + f" · {int(time.monotonic() - self.started)}s"
        if self.closing:
            label = "Đang dừng và lưu phiên…"
        prefs = self.host.state.preferences
        model = snapshot["configuration"]["model"] if active and snapshot else prefs.model
        budget = f"{number(prefs.max_tokens)} token / run"
        if active and snapshot and run:
            metrics = run["metrics"]
            charged = metrics.get("budget_charged_tokens", metrics.get("total_tokens"))
            limit = snapshot["configuration"]["max_tokens"]
            budget = (
                f"còn {number(max(0, limit - charged))} token"
                if charged is not None
                else "usage chưa đủ"
            )
        pending = f"  ·  {self._queue.qsize()} tin chờ" if not self._queue.empty() else ""
        if not self.follow_output and not self.dashboard_open:
            pending += "  ·  đang xem lịch sử"
        return [
            ("class:accent", "  " + prefix + " "),
            ("class:muted", clean(label, 75)),
            ("class:secondary", "   ·   " + str(model)),
            ("class:muted", "   ·   " + budget + pending),
        ]

    def hints(self) -> StyleAndTextTuples:
        if self.conversation_picker_open:
            text = "  ↑/↓ chọn · Enter mở · Gõ để tìm · PageUp/PageDown · Esc quay lại"
        elif self.dashboard_open:
            text = "  q / Esc trở lại   ·   PageUp/PageDown cuộn   ·   dữ liệu theo checkpoint"
        elif self.width < 82:
            text = "  Enter gửi · Ctrl+J xuống dòng · F2 dashboard · / lệnh"
        else:
            text = (
                "  Enter gửi   ·   Ctrl+J xuống dòng   ·   PageUp "
                "cuộn   ·   Ctrl+C dừng   ·   / lệnh"
            )
        return [("class:muted", text)]

    @staticmethod
    def _conversation_search_key(value: str) -> str:
        return "".join(
            char
            for char in unicodedata.normalize("NFKD", value.casefold().replace("đ", "d"))
            if not unicodedata.combining(char)
        )

    def _filter_conversations(self, _: object = None) -> None:
        selected = (
            self._conversation_matches[self._conversation_index].session_id
            if self._conversation_matches
            else None
        )
        query = self._conversation_search_key(self.conversation_search.text.strip())
        self._conversation_matches = [
            state
            for state in self._conversation_states
            if query in self._conversation_search_key(state.display_title)
            or query in state.session_id.casefold()
        ]
        self._conversation_index = next(
            (
                index
                for index, state in enumerate(self._conversation_matches)
                if state.session_id == selected
            ),
            0,
        )
        self._conversation_scroll = 0
        self.application.invalidate()

    def conversation_heading(self) -> StyleAndTextTuples:
        return [
            ("class:accent bold", "  MỞ CONVERSATION\n"),
            (
                "class:muted",
                f"  {len(self._conversation_matches)}/{len(self._conversation_states)}"
                " conversations"
                " · Mới tạo trước\n",
            ),
            ("class:muted", "  " + clean(self.host.store.root, self.width - 4)),
        ]

    def conversation_rows(self) -> StyleAndTextTuples:
        if not self._conversation_matches:
            return [("class:muted", "  Không tìm thấy conversation phù hợp.")]
        rows: StyleAndTextTuples = []
        width = max(12, self.width - 6)
        for index, state in enumerate(self._conversation_matches):
            selected = index == self._conversation_index
            title_style = "class:picker.selected" if selected else "class:picker.title"
            meta_style = "class:picker.selected-meta" if selected else "class:picker.meta"
            title = clean(state.display_title)
            if get_cwidth(title) > width:
                while get_cwidth(title) > width - 1:
                    title = title[:-1]
                title += "…"
            title += " " * max(0, width - get_cwidth(title))
            try:
                created = (
                    datetime.fromisoformat(state.created_at).astimezone().strftime("%d/%m/%Y %H:%M")
                )
            except ValueError:
                created = clean(state.created_at, 16)
            current = " · Đang mở" if state.session_id == self.host.state.session_id else ""
            meta = f"{created} · {len(state.run_ids)} transcripts{current} · {state.session_id[:8]}"
            meta = meta[:width].ljust(width)
            rows.extend(
                [
                    (title_style, ("  › " if selected else "    ") + title + "\n"),
                    (meta_style, "    " + meta + "\n"),
                    ("", "\n"),
                ]
            )
        return rows

    def conversation_cursor(self) -> Point:
        return Point(x=0, y=self._conversation_index * 3)

    def conversation_scroll(self, window: Window) -> int:
        height = window.render_info.window_height if window.render_info else 12
        selected = self._conversation_index * 3
        if selected < self._conversation_scroll:
            self._conversation_scroll = selected
        elif selected + 2 > self._conversation_scroll + height:
            self._conversation_scroll = max(0, selected + 2 - height)
        return self._conversation_scroll

    def conversation_details(self) -> StyleAndTextTuples:
        if not self._conversation_matches:
            return []
        state = self._conversation_matches[self._conversation_index]
        return [("class:muted", f"  ID {state.session_id}")]

    def open_conversation_picker(self) -> None:
        self._conversation_states = self.host.store.list_sessions()
        self._conversation_matches = []
        self._conversation_index = 0
        self.conversation_search.buffer.reset()
        self._filter_conversations()
        self._conversation_index = next(
            (
                index
                for index, state in enumerate(self._conversation_matches)
                if state.session_id == self.host.state.session_id
            ),
            0,
        )
        self.conversation_picker_open = True
        self.application.layout.focus(self.conversation_search)
        self.refresh()

    def close_conversation_picker(self) -> None:
        self.conversation_picker_open = False
        self.application.layout.focus(self.body if self.dashboard_open else self.input)
        self.refresh()

    def move_conversation(self, offset: int) -> None:
        self._conversation_index = max(
            0, min(len(self._conversation_matches) - 1, self._conversation_index + offset)
        )
        self.application.invalidate()

    def body_text(self) -> StyleAndTextTuples:
        key = (
            self.width,
            self.revision,
            self.host.appearance.model_dump_json(),
            id(self.latest_snapshot) if self.dashboard_open else None,
            self.dashboard_open,
        )
        if key != self._render_key:
            if self.dashboard_open:
                from rich.padding import Padding

                view: RenderableType = Padding(
                    status_view(
                        self.host.state, self.latest_snapshot, self.host.appearance, self.width - 4,
                        model_diagnostics=self.host.model_diagnostics(),
                    ),
                    (1, 2),
                )
            else:
                view = Group(
                    welcome_view(self.host.state, self.host.appearance, self.host.args.workspace),
                    *(
                        message_view(role, text, self.host.appearance)
                        for role, text in self.messages
                    ),
                )
            rendered = ansi_view(view, self.width, self.host.appearance).rstrip("\n")
            self.line_count = rendered.count("\n") + 1
            self._rendered = to_formatted_text(ANSI(rendered))
            self._render_key = key
        return self._rendered

    def body_cursor(self) -> Point:
        return Point(
            x=0, y=max(0, self.line_count - 1) if self.follow_output else self.scroll_offset
        )

    def vertical_scroll(self, window: Window) -> int:
        height = window.render_info.window_height if window.render_info else 16
        maximum = max(0, self.line_count - height)
        return maximum if self.follow_output else min(self.scroll_offset, maximum)

    def scroll(self, lines: int) -> None:
        current = self.body.vertical_scroll if self.follow_output else self.scroll_offset
        height = self.body.render_info.window_height if self.body.render_info else 16
        maximum = max(0, self.line_count - height)
        self.scroll_offset = max(0, min(maximum, current + lines))
        self.follow_output = self.scroll_offset >= maximum
        self.application.invalidate()

    def refresh(self) -> None:
        self.revision += 1
        self.application.invalidate()

    def _append(self, role: str, content: RenderableType) -> None:
        if role == "notice" and self.messages and self.messages[-1][0] == "notice":
            self.messages[-1] = (role, str(self.messages[-1][1]) + "\n" + str(content))
        else:
            self.messages.append((role, content))
        self.follow_output = True
        self.refresh()

    def add(self, role: str, content: RenderableType) -> None:
        if self._loop is not None and threading.get_ident() != self._thread_id:
            self._loop.call_soon_threadsafe(self._append, role, content)
        else:
            self._append(role, content)

    def activity(self, message: str) -> None:
        self.phase = clean(message, 80).rstrip(".…")
        if "tài liệu" in message or "kết nối" in message:
            self.add("tool", clean(message))
        self.application.invalidate()

    def update_snapshot(self, snapshot: dict[str, Any]) -> None:
        self.latest_snapshot = snapshot
        self.application.invalidate()

    def reset_history(self) -> None:
        self.messages = [
            ("user" if item.role == "user" else "assistant", item.content)
            for item in self.host.state.conversation
        ]
        self.follow_output = True
        self.refresh()

    def select_command(self, prefix: str) -> None:
        self.input.buffer.document = Document(prefix, cursor_position=len(prefix))
        self.application.layout.focus(self.input)
        self.input.buffer.start_completion(select_first=True)

    def open_dashboard(self) -> None:
        self.latest_snapshot = self.host.snapshot()
        self.dashboard_open = True
        self.follow_output = False
        self.scroll_offset = 0
        self.application.layout.focus(self.body)
        self.refresh()

    def close_dashboard(self) -> None:
        self.dashboard_open = False
        self.follow_output = True
        self.application.layout.focus(self.input)
        self.refresh()

    async def _execute(self, line: str) -> None:
        try:
            await self.host.execute(line)
        except ValidationError as exc:
            self.host._command_errors += 1
            self.add("error", exc.errors()[0]["msg"].removeprefix("Value error, "))
        except ModelCancelledError:
            self.add("warning", "Đã dừng yêu cầu hiện tại.")
        except Exception as exc:
            self.host._command_errors += 1
            self.add("error", clean(exc))
        finally:
            self.refresh()

    async def _consume(self) -> None:
        while not self._queue.empty() and not self.closing:
            line = self._queue.get_nowait()
            self.busy = True
            self.started = time.monotonic()
            self.phase = (
                "Đang chờ run"
                if line == "/wait"
                else "Đang xử lý"
                if line.startswith("/")
                else "Đang suy nghĩ"
            )
            display = (
                "/verify canary [đã ẩn]" if line.casefold().startswith("/verify canary ") else line
            )
            self.add("user", display)
            try:
                await self._execute(line)
            finally:
                self.busy = False
                self._queue.task_done()
                self.refresh()

    def enqueue(self, line: str) -> None:
        if self.closing or not line.strip():
            return
        command = line.split(maxsplit=1)[0].lower()
        if command in {"/exit", "/quit"}:
            self.application.create_background_task(self.request_exit())
            return
        if command in {"/stop", "/status", "/dashboard"}:
            self.add("user", line)
            task = asyncio.create_task(self._execute(line))
            self._urgent.add(task)
            task.add_done_callback(self._urgent.discard)
            return
        self._queue.put_nowait(line)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._consume())
        self.application.invalidate()

    async def interrupt(self) -> None:
        if self.conversation_picker_open:
            self.close_conversation_picker()
            return
        if self.dashboard_open:
            self.close_dashboard()
            return
        if self.busy:
            self.host.cancel_current_request()
            self.phase = "Đang dừng yêu cầu"
        if self.host.runner.running:
            await self._execute("/stop")
        elif not self.busy:
            self.input.buffer.reset()
            self.add("notice", "Ctrl+D hoặc /exit để lưu phiên và thoát.")
        self.application.invalidate()

    async def request_exit(self) -> None:
        if self.closing:
            return
        self.closing = True
        self.host.cancel_current_request()
        if self.host.runner.running:
            await self._execute("/stop")
        if self._worker is not None:
            await self._worker
        if self._urgent:
            await asyncio.gather(*self._urgent)
        await self.host.execute("/exit")
        self.application.exit()

    def bindings(self) -> KeyBindings:
        bindings = KeyBindings()
        picker_open = Condition(lambda: self.conversation_picker_open)
        composer_open = Condition(
            lambda: not self.dashboard_open and not self.conversation_picker_open
        )

        @bindings.add("up", filter=picker_open, eager=True)
        def previous_conversation(event: KeyPressEvent) -> None:
            self.move_conversation(-1)

        @bindings.add("down", filter=picker_open, eager=True)
        def next_conversation(event: KeyPressEvent) -> None:
            self.move_conversation(1)

        @bindings.add("enter", filter=picker_open, eager=True)
        def open_selected_conversation(event: KeyPressEvent) -> None:
            if self._conversation_matches:
                identity = self._conversation_matches[self._conversation_index].session_id
                self.close_conversation_picker()
                self.enqueue("/resume " + identity)

        @bindings.add("escape", filter=picker_open, eager=True)
        def cancel_conversation_picker(event: KeyPressEvent) -> None:
            self.close_conversation_picker()

        @bindings.add("pageup", filter=picker_open, eager=True)
        def previous_conversation_page(event: KeyPressEvent) -> None:
            height = self.conversation_list.render_info
            self.move_conversation(-max(1, height.window_height // 3 if height else 4))

        @bindings.add("pagedown", filter=picker_open, eager=True)
        def next_conversation_page(event: KeyPressEvent) -> None:
            height = self.conversation_list.render_info
            self.move_conversation(max(1, height.window_height // 3 if height else 4))

        @bindings.add("enter", filter=composer_open)
        def submit(event: KeyPressEvent) -> None:
            buffer = self.input.buffer
            if buffer.complete_state and buffer.complete_state.current_completion:
                buffer.apply_completion(buffer.complete_state.current_completion)
                if buffer.text in {"/target", "/target-model", "/auth", "/docs", "/name"}:
                    buffer.insert_text(" ")
                    return
            line = buffer.text.strip()
            if line:
                if not line.startswith("/verify "):
                    buffer.append_to_history()
                buffer.reset()
                self.enqueue(line)

        @bindings.add("c-j", filter=composer_open)
        @bindings.add("escape", "enter", filter=composer_open)
        def newline(event: KeyPressEvent) -> None:
            self.input.buffer.insert_text("\n")

        @bindings.add("c-c")
        def interrupt(event: KeyPressEvent) -> None:
            event.app.create_background_task(self.interrupt())

        @bindings.add("c-d")
        def leave(event: KeyPressEvent) -> None:
            if self.conversation_picker_open:
                self.close_conversation_picker()
            elif self.input.text and not self.dashboard_open:
                self.input.buffer.delete()
            else:
                event.app.create_background_task(self.request_exit())

        @bindings.add("f2", filter=~picker_open)
        def toggle_dashboard(event: KeyPressEvent) -> None:
            if self.dashboard_open:
                self.close_dashboard()
            else:
                self.open_dashboard()

        @bindings.add("pageup", filter=~picker_open)
        def page_up(event: KeyPressEvent) -> None:
            self.scroll(-max(4, event.app.output.get_size().rows - 10))

        @bindings.add("pagedown", filter=~picker_open)
        def page_down(event: KeyPressEvent) -> None:
            self.scroll(max(4, event.app.output.get_size().rows - 10))

        @bindings.add("q", filter=Condition(lambda: self.dashboard_open) & ~picker_open)
        @bindings.add("escape", filter=Condition(lambda: self.dashboard_open) & ~picker_open)
        def close_dashboard(event: KeyPressEvent) -> None:
            self.close_dashboard()

        return bindings

    async def run(self, startup: list[str]) -> None:
        self._loop = asyncio.get_running_loop()
        self._thread_id = threading.get_ident()

        def start() -> None:
            for command in startup:
                self.enqueue(command)

        try:
            await self.application.run_async(pre_run=start)
        finally:
            if self._worker is not None and not self._worker.done():
                self.host.cancel_current_request()
                await self._worker
