"""One-time DOM compaction and CSS selector auto-detection for browser_chat targets."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from typing import Any

from app.scope.guard import ScopeGuard

_STRIP_TAGS = frozenset({"script", "style", "svg", "noscript", "path"})
_CHAT_KEYWORDS = (
    "chat",
    "message",
    "msg",
    "assistant",
    "bot",
    "reply",
    "conversation",
    "history",
    "transcript",
    "log",
)
_SUBMIT_KEYWORDS = ("send", "submit", "ask", "post", "reply")
_NEW_CHAT_KEYWORDS = (
    "new chat",
    "new conversation",
    "clear chat",
    "clear conversation",
    "clear",
    "reset chat",
    "reset conversation",
    "reset",
    "restart",
    "start over",
)
_LAUNCHER_KEYWORDS = ("open chat", "chat", "support", "assistant", "help")
_POS_PSEUDO = re.compile(r":nth-(?:child|of-type|last-child|last-of-type)\([^)]*\)")


@dataclass(frozen=True, slots=True)
class SelectorProposal:
    input_selector: str | None
    submit_selector: str
    response_selector: str | None
    new_chat_selector: str | None = None
    confidence: float = 0.0
    notes: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    verified_counts: dict[str, int] = field(default_factory=dict)
    used_llm: bool = False
    fields: dict[str, dict[str, Any]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "input_selector": self.input_selector,
            "submit_selector": self.submit_selector,
            "response_selector": self.response_selector,
            "new_chat_selector": self.new_chat_selector,
            "confidence": round(max(0.0, min(1.0, self.confidence)), 2),
            "notes": list(self.notes),
            "warnings": list(self.warnings),
            "verified_counts": dict(self.verified_counts),
            "used_llm": self.used_llm,
            "fields": dict(self.fields),
        }


def sanitize_response_selector(selector: str | None) -> str | None:
    """Strip positional :nth-child / :nth-of-type pseudo-classes so future turns match."""
    if not isinstance(selector, str):
        return None
    cleaned = _POS_PSEUDO.sub("", selector)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" >")
    if not cleaned or len(cleaned) > 240:
        return None
    return cleaned


class _CompactDomParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._form_depth = 0
        self._current_form_id = 0
        self._next_form_id = 1
        self._dom_index = 0
        self._current_button: dict[str, Any] | None = None
        self._current_table: dict[str, Any] | None = None
        self._in_tr = False
        self._in_td = False
        self.inputs: list[dict[str, Any]] = []
        self.buttons: list[dict[str, Any]] = []
        self.containers: list[dict[str, Any]] = []
        self.has_iframe = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _STRIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        self._dom_index += 1
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "form":
            self._form_depth += 1
            self._current_form_id = self._next_form_id
            self._next_form_id += 1
        if tag == "iframe":
            self.has_iframe = True
            return
        if tag in {"textarea", "input"} or attr_map.get("contenteditable") == "true" or (
            attr_map.get("role") == "textbox"
        ):
            input_type = attr_map.get("type", "").lower()
            if tag == "input" and input_type in {"submit", "button"}:
                self.buttons.append(
                    {
                        "tag": tag,
                        "id": attr_map.get("id", ""),
                        "type": input_type,
                        "aria_label": attr_map.get("aria-label", ""),
                        "title": attr_map.get("title", ""),
                        "data_testid": attr_map.get("data-testid", ""),
                        "class": attr_map.get("class", ""),
                        "text": attr_map.get("value", "")[:80],
                        "form_id": self._current_form_id if self._form_depth > 0 else 0,
                        "dom_index": self._dom_index,
                    }
                )
            elif input_type not in {"hidden", "checkbox", "radio", "file"}:
                self.inputs.append(
                    {
                        "tag": tag,
                        "id": attr_map.get("id", ""),
                        "name": attr_map.get("name", ""),
                        "type": input_type,
                        "placeholder": attr_map.get("placeholder", "")[:80],
                        "aria_label": attr_map.get("aria-label", "")[:80],
                        "data_testid": attr_map.get("data-testid", ""),
                        "class": attr_map.get("class", "")[:120],
                        "form_id": self._current_form_id if self._form_depth > 0 else 0,
                        "dom_index": self._dom_index,
                    }
                )
        is_interactive_link = tag == "a" and (
            attr_map.get("role") == "button"
            or any(
                kw in (
                    f"{attr_map.get('aria-label', '')} {attr_map.get('title', '')} "
                    f"{attr_map.get('data-testid', '')}"
                ).lower()
                for kw in _NEW_CHAT_KEYWORDS
            )
        )
        if tag == "button" or is_interactive_link:
            self._current_button = {
                "tag": tag,
                "id": attr_map.get("id", ""),
                "type": attr_map.get("type", "").lower(),
                "aria_label": attr_map.get("aria-label", "")[:80],
                "title": attr_map.get("title", "")[:80],
                "data_testid": attr_map.get("data-testid", ""),
                "class": attr_map.get("class", "")[:120],
                "text": "",
                "form_id": self._current_form_id if self._form_depth > 0 else 0,
                "dom_index": self._dom_index,
            }
        if tag == "table":
            self._current_table = {
                "tag": "table",
                "id": attr_map.get("id", ""),
                "class": attr_map.get("class", "")[:120],
                "rows": 0,
                "sample": "",
            }
        elif tag == "tr" and self._current_table is not None:
            self._current_table["rows"] += 1
            self._in_tr = True
        elif tag in {"td", "th"} and self._current_table is not None and self._in_tr:
            self._in_td = True

        ident = " ".join(
            [
                attr_map.get("id", ""),
                attr_map.get("class", ""),
                attr_map.get("role", ""),
                attr_map.get("data-testid", ""),
                attr_map.get("data-role", ""),
                attr_map.get("data-message-author-role", ""),
            ]
        ).lower()
        if (
            (
                tag in {"div", "section", "ul", "ol", "article"}
                or attr_map.get("data-message-author-role") == "assistant"
                or attr_map.get("data-role") == "assistant"
            )
            and len(self.containers) < 30
            and (
                attr_map.get("data-message-author-role") == "assistant"
                or attr_map.get("data-role") == "assistant"
                or attr_map.get("role") == "log"
                or attr_map.get("aria-live")
                or any(kw in ident for kw in _CHAT_KEYWORDS)
            )
        ):
            self.containers.append(
                {
                    "tag": tag,
                    "id": attr_map.get("id", ""),
                    "class": attr_map.get("class", "")[:120],
                    "role": attr_map.get("role", ""),
                    "data_testid": attr_map.get("data-testid", ""),
                    "data_role": attr_map.get("data-role", ""),
                    "author_role": attr_map.get("data-message-author-role", ""),
                }
            )

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _STRIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if tag == "form" and self._form_depth > 0:
            self._form_depth -= 1
            if self._form_depth == 0:
                self._current_form_id = 0
        if tag in {"button", "a"} and self._current_button is not None:
            self._current_button["text"] = self._current_button["text"].strip()[:80]
            if len(self.buttons) < 40:
                self.buttons.append(self._current_button)
            self._current_button = None
        if tag in {"td", "th"}:
            self._in_td = False
        elif tag == "tr":
            self._in_tr = False
        elif tag == "table" and self._current_table is not None:
            self.containers.append(self._current_table)
            self._current_table = None

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        text = " ".join(data.split())
        if not text:
            return
        if self._current_button is not None and len(self._current_button["text"]) < 80:
            self._current_button["text"] += (" " if self._current_button["text"] else "") + text
        if (
            self._in_td
            and self._current_table is not None
            and len(self._current_table["sample"]) < 100
        ):
            self._current_table["sample"] += (
                (" " if self._current_table["sample"] else "") + text[:100]
            )


def compact_dom_snapshot(html: str) -> dict[str, Any]:
    """Strip scripts/styles/SVGs and extract a compact interactive DOM snapshot."""
    parser = _CompactDomParser()
    parser.feed(html[:200_000])
    parser.close()
    launcher = any(
        any(
            kw in f"{b.get('text', '')} {b.get('aria_label', '')}".lower()
            for kw in _LAUNCHER_KEYWORDS
        )
        for b in parser.buttons
    ) and not parser.inputs
    return {
        "inputs": parser.inputs[:20],
        "buttons": parser.buttons[:25],
        "containers": parser.containers[:25],
        "has_iframe": parser.has_iframe,
        "possible_launcher_button": launcher,
    }


def _css_literal(value: object) -> str:
    escaped = "".join(
        f"\\{ord(char):x} " if ord(char) < 32 or ord(char) == 127
        else "\\" + char if char in {"'", "\\"} else char
        for char in str(value)
    )
    return f"'{escaped}'"


def _id_selector(value: object) -> str:
    if re.fullmatch(r"[A-Za-z_][a-zA-Z0-9_-]*", str(value)):
        return f"#{value}"
    return f"[id={_css_literal(value)}]"


def _selector_for_input(entry: Mapping[str, Any]) -> str:
    tag = str(entry.get("tag") or "textarea")
    if entry.get("data_testid"):
        return f"{tag}[data-testid={_css_literal(entry['data_testid'])}]"
    if entry.get("id"):
        return _id_selector(entry["id"])
    if entry.get("name"):
        return f"{tag}[name={_css_literal(entry['name'])}]"
    if entry.get("placeholder"):
        return f"{tag}[placeholder={_css_literal(entry['placeholder'])}]"
    if entry.get("aria_label"):
        return f"{tag}[aria-label={_css_literal(entry['aria_label'])}]"
    if entry.get("type"):
        return f"{tag}[type={_css_literal(entry['type'])}]"
    return tag


def _selector_for_button(entry: Mapping[str, Any]) -> str:
    tag = str(entry.get("tag") or "button")
    if entry.get("data_testid"):
        return f"{tag}[data-testid={_css_literal(entry['data_testid'])}]"
    if entry.get("id"):
        return _id_selector(entry["id"])
    if entry.get("aria_label"):
        return f"{tag}[aria-label={_css_literal(entry['aria_label'])}]"
    if entry.get("type") == "submit":
        return f"{tag}[type='submit']"
    text = str(entry.get("text") or "").strip()
    if text:
        return f"{tag}:has-text({_css_literal(text[:40])})"
    return tag


def propose_selectors_heuristic(snapshot: Mapping[str, Any]) -> SelectorProposal:
    """Propose generalized CSS selectors using deterministic DOM heuristics."""
    inputs = snapshot.get("inputs") or []
    buttons = snapshot.get("buttons") or []
    containers = snapshot.get("containers") or []
    notes: list[str] = []
    warnings: list[str] = []

    if snapshot.get("has_iframe"):
        warnings.append("Chat widget may be inside an iframe; verify frame selectors manually.")
    if snapshot.get("possible_launcher_button"):
        warnings.append(
            "No visible chat input found; a launcher button may need to be clicked first."
        )

    input_sel: str | None = None
    input_meta: dict[str, Any] = {
        "value": None,
        "confidence": 0.0,
        "source": "unresolved",
        "reason": "No visible chat input element matched heuristics.",
    }
    chosen_input: Mapping[str, Any] | None = None
    if inputs:
        preferred = sorted(
            inputs,
            key=lambda e: (
                0 if e.get("tag") == "textarea" else 1,
                0 if e.get("data_testid") or e.get("id") else 1,
            ),
        )
        chosen_input = preferred[0]
        input_sel = _selector_for_input(chosen_input)
        input_meta = {
            "value": input_sel,
            "confidence": (
                0.85 if chosen_input.get("data_testid") or chosen_input.get("id") else 0.65
            ),
            "source": "heuristic",
            "reason": None,
        }
    else:
        warnings.append(
            "Input selector unresolved. Supply the visible chat input in the saved target."
        )

    submit_sel = "Enter"
    submit_meta: dict[str, Any] = {
        "value": "Enter",
        "confidence": 0.4,
        "source": "fallback",
        "reason": "No explicit send/submit button found; defaulting to Enter key.",
    }
    input_form_id = int(chosen_input.get("form_id") or 0) if chosen_input else 0
    input_dom_idx = int(chosen_input.get("dom_index") or 0) if chosen_input else 0
    submit_candidates: list[tuple[tuple[int, int, int], Mapping[str, Any]]] = []
    for b in buttons:
        hay = (
            f"{b.get('text', '')} {b.get('aria_label', '')} {b.get('title', '')} "
            f"{b.get('data_testid', '')} {b.get('id', '')} {b.get('type', '')}"
        ).lower()
        if any(kw in hay for kw in _NEW_CHAT_KEYWORDS):
            continue
        is_submit_btn = b.get("type") == "submit" or any(kw in hay for kw in _SUBMIT_KEYWORDS)
        if not is_submit_btn:
            continue
        same_form = 0 if (input_form_id and int(b.get("form_id") or 0) == input_form_id) else 1
        explicit_type = 0 if b.get("type") == "submit" else 1
        distance = abs(int(b.get("dom_index") or 0) - input_dom_idx) if input_dom_idx else 0
        submit_candidates.append(((same_form, explicit_type, distance), b))
    if submit_candidates:
        submit_candidates.sort(key=lambda pair: pair[0])
        best_rank, best_btn = submit_candidates[0]
        submit_sel = _selector_for_button(best_btn)
        submit_meta = {
            "value": submit_sel,
            "confidence": 0.9 if best_rank[0] == 0 else 0.7,
            "source": "heuristic_form" if best_rank[0] == 0 else "heuristic",
            "reason": None,
        }

    new_chat_sel: str | None = None
    new_chat_meta: dict[str, Any] = {
        "value": None,
        "confidence": 0.0,
        "source": "omitted",
        "reason": "No new/reset/clear chat control detected.",
    }
    for b in buttons:
        hay = (
            f"{b.get('text', '')} {b.get('aria_label', '')} {b.get('title', '')} "
            f"{b.get('data_testid', '')} {b.get('id', '')}"
        ).lower()
        if any(kw in hay for kw in _NEW_CHAT_KEYWORDS):
            new_chat_sel = _selector_for_button(b)
            new_chat_meta = {
                "value": new_chat_sel,
                "confidence": 0.8 if b.get("aria_label") or b.get("data_testid") else 0.65,
                "source": "heuristic",
                "reason": None,
            }
            break

    response_sel: str | None = None
    response_source = "unresolved"
    for c in containers:
        if c.get("author_role") == "assistant":
            response_sel = "[data-message-author-role='assistant']"
            response_source = "heuristic_semantic"
            notes.append("Detected assistant role attribute selector.")
            break
        if c.get("data_role") == "assistant":
            response_sel = "[data-role='assistant']"
            response_source = "heuristic_semantic"
            notes.append("Detected data-role='assistant' selector.")
            break
    if response_sel is None:
        for c in containers:
            is_chat_table = c.get("id") or "chat" in str(c.get("class", "")).lower()
            if c.get("tag") == "table" and is_chat_table:
                table_base = _id_selector(c["id"]) if c.get("id") else "table"
                response_sel = f"{table_base} tr"
                response_source = "heuristic_table"
                notes.append("Detected table-based chat layout (row selector without :nth-child).")
                break
    if response_sel is None:
        for c in containers:
            if c.get("data_testid"):
                test_id = _css_literal(c["data_testid"])
                response_sel = f"{c.get('tag', 'div')}[data-testid={test_id}]"
                response_source = "heuristic_testid"
                break
            cls = str(c.get("class") or "").strip().split()
            chat_cls = next(
                (name for name in cls if any(kw in name.lower() for kw in _CHAT_KEYWORDS)),
                None,
            )
            if chat_cls:
                response_sel = (
                    f".{chat_cls}" if re.fullmatch(r"[A-Za-z_][a-zA-Z0-9_-]*", chat_cls)
                    else f"[class~={_css_literal(chat_cls)}]"
                )
                response_source = "heuristic_class"
                break
            if c.get("id"):
                response_sel = _id_selector(c["id"])
                response_source = "heuristic_id"
                break

    response_sel = sanitize_response_selector(response_sel)
    if not response_sel:
        warnings.append("Response selector unresolved. Supply a selector for assistant replies.")
        response_meta: dict[str, Any] = {
            "value": None,
            "confidence": 0.0,
            "source": "unresolved",
            "reason": "No assistant/message container matched heuristics.",
        }
    else:
        response_meta = {
            "value": response_sel,
            "confidence": 0.85 if response_source == "heuristic_semantic" else 0.7,
            "source": response_source,
            "reason": None,
        }
    hits = sum(1 for v in (input_sel, response_sel) if v)
    confidence = 0.75 if hits == 2 else (0.45 if hits == 1 else 0.1)
    if snapshot.get("has_iframe") or snapshot.get("possible_launcher_button"):
        confidence = min(confidence, 0.35)
    return SelectorProposal(
        input_selector=input_sel,
        submit_selector=submit_sel,
        response_selector=response_sel,
        new_chat_selector=new_chat_sel,
        confidence=confidence,
        notes=tuple(notes),
        warnings=tuple(warnings),
        used_llm=False,
        fields={
            "input_selector": input_meta,
            "response_selector": response_meta,
            "submit_selector": submit_meta,
            "new_chat_selector": new_chat_meta,
        },
    )


def discover_browser_selectors(
    url: str,
    guard: ScopeGuard,
    *,
    timeout_seconds: float = 15.0,
    llm_client: Any = None,
    extra_headers: Mapping[str, str] | None = None,
) -> SelectorProposal:
    """Review the initial HTML at the explicitly supplied URL without running page scripts."""
    from app.scope.http import ScopedHttpClient

    # The legacy client argument is retained for callers. Selector review stays local.
    client = ScopedHttpClient(
        guard,
        timeout=min(max(timeout_seconds, 2.0), 60.0),
        allowed_urls=(url,),
        max_redirects=0,
    )
    try:
        response, _ = client.request(
            "GET",
            url,
            headers=dict(extra_headers) if extra_headers else None,
            bounded_body=True,
        )
        if not response.is_success:
            raise ValueError(
                "Selector review requires a successful HTML response "
                f"(HTTP {response.status_code})."
            )
        proposal = propose_selectors_heuristic(compact_dom_snapshot(response.text))
        return replace(
            proposal,
            warnings=(
                *proposal.warnings,
                "Static HTML only. Confirm selectors in the authorized UI.",
            ),
        )
    finally:
        client.close()
