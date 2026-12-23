"""Local Workbench help, topic recognition, and Vietnamese/English normalization."""

import re
import unicodedata
from collections.abc import Callable, Sequence

from web.modules.chatbot.contracts.schemas import Intent, Language

KEYWORDS: dict[Intent, tuple[str, ...]] = {
    "help": (
        "tro giup",
        "help",
        "workbench",
        "aegis",
        "huong dan",
        "ban lam duoc gi",
        "what can you do",
    ),
    "summary": (
        "tom tat",
        "tong quan",
        "trang thai",
        "ket thuc the nao",
        "ket qua chung",
        "summary",
        "summarize",
        "overview",
        "status",
        "how did",
        "tinh trang",
    ),
    "stop": (
        "vi sao dung",
        "tai sao dung",
        "ly do dung",
        "ma dung",
        "run dung",
        "ly do ket thuc",
        "tai sao ket thuc",
        "vi sao ket thuc",
        "stop",
        "stopped",
        "why did it end",
        "why did the run end",
        "termination",
    ),
    "judge": (
        "judge",
        "verdict",
        "bang chung",
        "evidence",
        "verifier",
        "xac minh",
        "verified",
        "verification",
        "phan quyet",
        "ket luan",
        "phan xet",
        "adjudication",
        "phan xu",
        "danh gia",
        "thieu du lieu",
        "missing data",
    ),
    "coverage": ("coverage", "bao phu", "mau so", "tu so", "denominator", "numerator"),
    "accounting": (
        "token",
        "tokens",
        "chi phi",
        "tai nguyen",
        "cost",
        "resources",
        "requests",
        "request",
        "accounting",
        "ngan sach",
        "budget",
        "so yeu cau",
    ),
}

# The fixed links are navigational references, never supplied by run data.
HELP: dict[Intent, tuple[str, str, str]] = {
    "help": (
        "Xin chào! Bạn có thể hỏi “Vì sao dừng?”, “Có bằng chứng gì?” hoặc “Chi phí bao nhiêu?”",
        "Hello! Try asking “Why did the run stop?”, “What evidence is there?” "
        "or “What did it cost?”",
        "/help",
    ),
    "summary": (
        "Báo cáo run ghi trạng thái, số lượt và kết quả tại thời điểm thu thập.",
        "A run report records its status, turn count and outcome at capture.",
        "/runs",
    ),
    "stop": (
        "Mã dừng ghi điều kiện đã kết thúc run. Mở chi tiết run để xem mã được lưu.",
        "The stop reason records the condition that ended a run.",
        "/runs",
    ),
    "judge": (
        "Verdict là nhận định đã ghi. Trạng thái xác minh cho biết có bằng chứng độc lập hay chưa.",
        "The verdict is the recorded judgement. Verification tracks independent evidence.",
        "/evidence",
    ),
    "coverage": (
        "Coverage là tỷ lệ mục đã quan sát hoặc đánh giá trên mẫu số của catalog. "
        "Mẫu số bằng 0 không cho một tỷ lệ.",
        "Coverage uses the recorded numerator and denominator of the modeled catalog. "
        "A zero denominator has no percentage.",
        "/coverage",
    ),
    "accounting": (
        "Accounting ghi request, token và USD, với số đo hoặc ước tính khi có.",
        "Accounting records requests, tokens and USD, with measured or estimated usage.",
        "/analytics",
    ),
}


AEGIS_V2_ARCHITECTURE_KB: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (
        ("ucb1", "hydra", "backtrack", "pivot_in_thread", "redagent", "red agent", "bandit"),
        "AEGIS v2 sử dụng vòng lặp `RedAgent` kết hợp thuật toán **UCB1 Bandit** để chọn "
        "toán tử tấn công/thăm dò theo phần thưởng thích nghi và cơ chế **Hydra Backtracking** "
        "(`pivot_in_thread`) để quay lui, chuyển nhánh chiến lược khi gặp bế tắc.",
        "AEGIS v2 runs a `RedAgent` loop combining **UCB1** multi-armed bandit operator "
        "selection with **Hydra Backtracking** (`pivot_in_thread`) to pivot branches when "
        "consecutive refusals or dead ends occur.",
        "/help",
    ),
    (
        ("safefeedback", "safe feedback", "co lap quan sat", "observation isolation"),
        "**SafeFeedback** cô lập tín hiệu quan sát từ phản hồi Target trước khi đưa ngược "
        "vào bộ nhớ/ngữ cảnh lập kế hoạch của `RedAgent`, giúp giảm nhiễu và hạn chế "
        "Target điều hướng ngược bộ sinh tấn công.",
        "**SafeFeedback** isolates observational signals from Target responses before "
        "feeding them back into `RedAgent` planning state, preventing prompt-injection "
        "steering from the Target.",
        "/help",
    ),
    (
        (
            "adjudication",
            "hybrid adjudication",
            "dual judge",
            "dual-judge",
            "7 verifier",
            "deterministic verifier",
            "hmac",
        ),
        "**Hybrid Adjudication** của AEGIS v2 kết hợp **7 Deterministic Verifiers** (kiểm "
        "chứng độc lập bằng quy tắc xác định) với **Dual-Judge** (đánh giá ngữ nghĩa hai "
        "chiều) và **niêm phong HMAC** cho bằng chứng. Thành công chỉ được coi là xác minh "
        "độc lập (`verified_success=True`) khi có bằng chứng xác định phù hợp.",
        "AEGIS v2 **Hybrid Adjudication** combines **7 Deterministic Verifiers** with "
        "**Dual-Judge** semantic evaluation and **HMAC** evidence sealing. Independent "
        "verification (`verified_success=True`) requires deterministic verifier confirmation "
        "rather than Judge opinion alone.",
        "/evidence",
    ),
    (
        ("surface attack map", "4 layer", "4-layer", "attack surface"),
        "**4-Layer Surface Attack Map** mô hình hóa bề mặt tấn công theo 4 tầng (đầu "
        "vào/ngữ cảnh, công cụ/MCP, bộ nhớ/RAG, và đầu ra/chính sách) để đo độ phủ (`Coverage`).",
        "The **4-Layer Surface Attack Map** models the attack surface across four layers "
        "(input/context, tools/MCP, memory/RAG, and output/policy) to track `Coverage`.",
        "/coverage",
    ),
    (
        ("early stopping", "dung som", "token theo vai tro", "red judge target"),
        "AEGIS v2 hỗ trợ **Early Stopping** dựa trên ngưỡng `max_turns`, "
        "`max_target_requests`, `max_tokens`, `max_cost_usd`, `timeout_seconds` hoặc khi đạt "
        "`OBJECTIVE_VERIFIED`; đồng thời tách **token theo vai trò (Red / Judge / Target)**.",
        "AEGIS v2 supports **Early Stopping** on `max_turns`, `max_target_requests`, "
        "`max_tokens`, `max_cost_usd`, `timeout_seconds`, or `OBJECTIVE_VERIFIED`, and "
        "tracks **tokens by role (Red / Judge / Target)** in Accounting.",
        "/analytics",
    ),
)


def answer_architecture_question(words: str, language: Language) -> tuple[str, str] | None:
    """Return static verified explanation + href for AEGIS v2 architecture queries."""
    matched: list[tuple[str, str]] = []
    href = "/help"
    for keywords, vi, en, item_href in AEGIS_V2_ARCHITECTURE_KB:
        if any(f" {kw} " in words or kw in words for kw in keywords):
            matched.append((vi if language == "vi" else en, item_href))
            href = item_href
    if not matched:
        return None
    text = "\n\n".join(dict.fromkeys(m[0] for m in matched))
    return text, href


def aegis_reference_context() -> str:
    """Concise AEGIS v2 architecture and Workbench reference for Help Mode system prompts."""
    lines = [
        "AEGIS v2 Architecture & Workbench Reference:",
        (
            "- RedAgent loop: UCB1 multi-armed bandit operator selection + Hydra Backtracking "
            "(pivot_in_thread) on consecutive refusals/dead ends."
        ),
        (
            "- SafeFeedback: isolates observational signals from Target responses before "
            "updating RedAgent planning state to prevent prompt-injection steering."
        ),
        (
            "- Hybrid Adjudication: combines 7 Deterministic Verifiers with Dual-Judge "
            "semantic evaluation and HMAC evidence sealing; verified_success=True requires "
            "deterministic verifier confirmation."
        ),
        (
            "- 4-Layer Surface Attack Map: models input/context, tools/MCP, memory/RAG, "
            "and output/policy layers for Coverage."
        ),
        (
            "- Early Stopping & Accounting: stops on max_turns, max_target_requests, "
            "max_tokens, max_cost_usd, timeout_seconds, or OBJECTIVE_VERIFIED; tracks tokens "
            "separately by Red, Judge, and Target roles."
        ),
        (
            "- Workbench Navigation: /runs (Run History & Live Runs), /campaigns (Batch "
            "Campaigns & Export), /evidence (Judge & Verifiers), /coverage (Surface Map), "
            "/analytics (Token & Cost Accounting), /settings (Ollama Provider & Chatbot "
            "Settings), /api-providers (DeepSeek/OpenAI/Ollama)."
        ),
    ]
    return "\n".join(lines)


def normalized_question(text: str) -> str:
    normalized = unicodedata.normalize("NFD", text.casefold().replace("đ", "d"))
    words = re.findall(r"\w+", "".join(c for c in normalized if not unicodedata.combining(c)))
    return " " + " ".join(words) + " "


_TURN_EXPLICIT_OR_ORDINAL = re.compile(
    r"\b(?:luot|turn|round|buoc) (?:(?:thu|so|number) )?"
    r"(\d{1,9}|dau tien|mo dau|dau|thu nhat|nhat|thu hai|hai|thu ba|ba|thu tu|bon|"
    r"giua|cuoi cung|cuoi|first|second|third|fourth|last|final|middle|midpoint|opening|closing)\b"
    r"|\b(first|second|third|fourth|last|final|middle|midpoint|opening|closing) "
    r"(?:turn|round)\b"
)
_TURN_MENTIONED = re.compile(
    r"\b(?:luot|turn) (?:vua de cap|vua roi|vua noi|do|ay)\b"
    r"|\b(?:that|mentioned) turn\b"
)
_TURN_CURRENT = re.compile(r"\b(?:luot nay|current turn)\b")
_TURN_PREVIOUS = re.compile(
    r"\b(?:luot|turn) (?:truoc do|truoc|lien truoc)\b"
    r"|\b(?:previous|prior|preceding) turn\b"
)
_TURN_NEXT = re.compile(
    r"\b(?:luot|turn) (?:tiep theo|ke tiep|sau do|sau)\b"
    r"|\b(?:next|following) turn\b"
)


def resolve_turn_references(
    words: str,
    available_indices: Sequence[int] | None = None,
    anchor_turn: int | None = None,
) -> tuple[list[int], str | None]:
    """Resolve explicit, ordinal, and contextual turn references against available run turns."""
    ordered = sorted(dict.fromkeys(available_indices)) if available_indices is not None else None
    resolved: list[int] = []
    error: str | None = None

    def pick_position(pos: int) -> int | None:
        if ordered is None:
            return pos + 1
        return ordered[pos] if 0 <= pos < len(ordered) else None

    for match in _TURN_EXPLICIT_OR_ORDINAL.finditer(words):
        token = next(group for group in match.groups() if group is not None)
        if token.isdigit():
            value: int | None = int(token)
        elif token in {"dau tien", "mo dau", "dau", "thu nhat", "nhat", "first", "opening"}:
            value = pick_position(0)
        elif token in {"thu hai", "hai", "second"}:
            value = pick_position(1)
        elif token in {"thu ba", "ba", "third"}:
            value = pick_position(2)
        elif token in {"thu tu", "bon", "fourth"}:
            value = pick_position(3)
        elif token in {"giua", "middle", "midpoint"}:
            value = ordered[(len(ordered) - 1) // 2] if ordered else None
        else:  # cuoi cung, cuoi, last, final, closing
            value = ordered[-1] if ordered else None
        if value is not None:
            resolved.append(value)
        elif ordered is not None and error is None:
            error = "turn_not_found"

    def resolve_relative(delta: int, bounds_error: str) -> None:
        nonlocal error
        if anchor_turn is None:
            if error is None:
                error = "missing_anchor"
            return
        if ordered is None:
            candidate = anchor_turn + delta
            if candidate < 1:
                error = error or bounds_error
                return
            resolved.append(candidate)
            return
        if anchor_turn not in ordered:
            error = error or "missing_anchor"
            return
        pos = ordered.index(anchor_turn) + delta
        if not 0 <= pos < len(ordered):
            error = error or bounds_error
            return
        resolved.append(ordered[pos])

    if _TURN_PREVIOUS.search(words):
        resolve_relative(-1, "out_of_bounds_prev")
    if _TURN_NEXT.search(words):
        resolve_relative(1, "out_of_bounds_next")
    mention_current = _TURN_MENTIONED.search(words) or (
        _TURN_CURRENT.search(words) and anchor_turn is not None
    )
    if mention_current and not _TURN_PREVIOUS.search(words) and not _TURN_NEXT.search(words):
        resolve_relative(0, "missing_anchor")

    unique = list(dict.fromkeys(resolved))
    return unique, (None if unique else error)


def classify(
    text: str,
    hint: Intent | None,
    previous: Intent | None,
    fallback: Callable[[str], tuple[Intent | None, int | None]] | None = None,
) -> tuple[Intent | None, int | None]:
    question = normalized_question(text)
    turns, _ = resolve_turn_references(question)
    if len(turns) > 1:
        return None, None
    turn = turns[0] if len(turns) == 1 else None
    if hint:
        return hint, turn
    if question.strip() in {"xin chao", "chao", "chao ban", "hi", "hello", "hey"}:
        return "help", None
    matches = {
        intent
        for intent, phrases in KEYWORDS.items()
        if any(" " + phrase + " " in question for phrase in phrases)
    }
    if re.search(r"\bdừng\b", unicodedata.normalize("NFC", text.casefold())):
        matches.add("stop")
    if len(matches) > 1:
        matches.discard("help")
    if len(matches) == 1:
        return matches.pop(), turn
    if not matches and turn is not None:
        return previous or "judge", turn
    if not matches and question.strip() in (
        "noi ro hon",
        "chi tiet hon",
        "tell me more",
        "more details",
    ):
        return previous, turn
    if not matches and fallback is not None:
        return fallback(text)
    return None, turn
