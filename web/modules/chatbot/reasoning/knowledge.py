"""Local Workbench help, topic recognition, and Vietnamese/English normalization."""

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from web.modules.chatbot.contracts.schemas import Intent, Language

_REPO_ROOT = Path(__file__).resolve().parents[4]
_ALLOWED_DOC_REL_PATHS: tuple[str, ...] = (
    "docs/AEGIS_V2_TECHNICAL_MANUAL.md",
    "README.md",
)
_CATALOG_HEADINGS: tuple[tuple[str, str, str], ...] = (
    ("### Mutation Operators", "mutation_operators", "/help"),
    ("### Baseline Tactics", "baseline_tactics", "/help"),
    ("### Curated Techniques", "curated_techniques", "/help"),
    ("### Deterministic Verifiers", "verifiers", "/evidence"),
)


@dataclass(frozen=True, slots=True)
class CatalogDocRow:
    section: str
    section_title: str
    entry_id: str
    raw_line: str
    norm_text: str
    norm_id: str
    href: str


_DOCS_CACHE: dict[str, object] = {"sig": None, "rows": ()}
_GUIDES_CACHE: dict[str, object] = {"sig": None, "sections": {}}

_GUIDE_TOPIC_CUES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("canary", ("canary", "disclosure mode", "allowed fragments", "canaryvalue"), "/help"),
    ("tool_policy", ("tool policy", "protected input", "protected output", "check invocation"), "/help"),
    ("post_turn_probes", ("post turn probe", "post turn probes", "match type", "css selector", "evidence kind"), "/help"),
    ("retrieval", ("source document id", "protected disclosure", "deterministic relationship", "retrieval ground truth"), "/help"),
    ("misinformation", ("forbidden claims", "required facts", "contradiction markers", "misinformation"), "/help"),
    ("resource_limits", ("resource limits", "max latency ms", "max response bytes", "max output chars", "max tool calls", "fail on timeout"), "/help"),
    ("output_sink", ("output sink", "expected effect"), "/help"),
    (
        "campaign_batch",
        (
            "batch json",
            "import json",
            "importjsoncases",
            "campaignitemcreate",
            "campaign batch",
            "import campaign",
            "campaign json",
            "extra body",
            "declared tools",
            "clone ground truth",
        ),
        "/campaigns",
    ),
    (
        "errors_422",
        ("422", "exact", "target objective", "synthetic rag tool", "validation error", "mistake", "description"),
        "/help",
    ),
    ("gt_summary", ("ground truth", "verificationconfiguration", "allowed keys"), "/help"),
)


def _extract_markdown_section(text: str, heading: str) -> str:
    lines = text.splitlines()
    collecting = False
    collected: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped == heading:
            collecting = True
            collected.append(line)
            continue
        if collecting and stripped.startswith("## ") and stripped != heading:
            break
        if collecting:
            collected.append(line)
    return "\n".join(collected).strip()


def _extract_subsection(section_text: str, prefix: str) -> str:
    lines = section_text.splitlines()
    collecting = False
    level = 0
    collected: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not collecting and stripped.startswith(prefix):
            collecting = True
            level = len(stripped) - len(stripped.lstrip("#"))
            collected.append(line)
            continue
        if collecting and stripped.startswith("#"):
            cur_level = len(stripped) - len(stripped.lstrip("#"))
            if cur_level <= level:
                break
        if collecting:
            collected.append(line)
    return "\n".join(collected).strip()


def _parse_guide_sections(text: str) -> dict[str, str]:
    gt_text = _extract_markdown_section(text, "## Ground Truth Authoring Guide")
    cb_text = _extract_markdown_section(text, "## Campaign Batch JSON Authoring Guide")
    sections: dict[str, str] = {}
    if gt_text:
        summary = _extract_subsection(gt_text, "### Summary of Allowed Keys")
        if summary:
            sections["gt_summary"] = summary
        errors = _extract_subsection(gt_text, "### Common Validation Errors")
        if errors:
            sections["errors_422"] = errors
        for key in (
            "canary",
            "tool_policy",
            "post_turn_probes",
            "retrieval",
            "misinformation",
            "resource_limits",
            "output_sink",
        ):
            schema = _extract_subsection(gt_text, f"#### `{key}`")
            example = _extract_subsection(gt_text, f"#### Example: `{key}`")
            chunk = "\n\n".join(p for p in (schema, example) if p)
            if chunk:
                sections[key] = chunk
        combined = _extract_subsection(gt_text, "#### Example: Combined")
        empty = _extract_subsection(gt_text, "#### Example: Empty")
        if combined or empty:
            sections["combined"] = "\n\n".join(p for p in (combined, empty) if p)
    if cb_text:
        sections["campaign_batch"] = cb_text
    return sections


def load_guide_sections() -> dict[str, str]:
    """Load and cache Ground Truth & Campaign Batch JSON guide sections from allowlisted docs."""
    files = _resolve_doc_files()
    sig = tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in files)
    if _GUIDES_CACHE.get("sig") == sig:
        return _GUIDES_CACHE["sections"]  # type: ignore[return-value]
    sections: dict[str, str] = {}
    for path in files:
        try:
            parsed = _parse_guide_sections(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if parsed:
            sections = parsed
            break
    _GUIDES_CACHE["sig"] = sig
    _GUIDES_CACHE["sections"] = sections
    return sections


def search_docs_guides(words: str, *, max_chars: int = 9000) -> tuple[str, str] | None:
    """Return only matching Ground Truth or Campaign Batch JSON guide snippets."""
    sections = load_guide_sections()
    if not sections:
        return None
    normalized = f" {words.replace('_', ' ').replace('-', ' ').strip()} "
    if not words.strip():
        return None

    picked: list[str] = []
    href = "/help"
    has_specific_gt = False
    gt_specific = {
        "canary",
        "tool_policy",
        "post_turn_probes",
        "retrieval",
        "misinformation",
        "resource_limits",
        "output_sink",
    }

    for key, cues, sec_href in _GUIDE_TOPIC_CUES:
        if key not in sections:
            continue
        if key == "gt_summary" and has_specific_gt:
            continue
        if any(cue in normalized for cue in cues):
            picked.append(key)
            if key in gt_specific:
                has_specific_gt = True
            if len(picked) == 1:
                href = sec_href

    if not picked:
        return None

    # Deduplicate while preserving priority order and stay within max_chars.
    parts: list[str] = []
    used = 0
    for key in dict.fromkeys(picked):
        block = sections[key]
        if not block:
            continue
        if parts and used + len(block) + 2 > max_chars:
            continue
        parts.append(block[:max_chars] if not parts and len(block) > max_chars else block)
        used += len(parts[-1]) + 2
    if not parts:
        return None
    return "\n\n".join(parts), href


def _resolve_doc_files() -> list[Path]:
    resolved: list[Path] = []
    root = _REPO_ROOT.resolve()
    for rel in _ALLOWED_DOC_REL_PATHS:
        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if candidate.is_file():
            resolved.append(candidate)
    return resolved


def _parse_catalog_markdown(text: str) -> list[CatalogDocRow]:
    rows: list[CatalogDocRow] = []
    current_section: tuple[str, str, str] | None = None
    in_catalogs = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "## Reference Catalogs":
            in_catalogs = True
            current_section = None
            continue
        if in_catalogs and stripped.startswith("## ") and stripped != "## Reference Catalogs":
            break
        if not in_catalogs:
            continue
        matched_head = next(
            ((prefix, key, href) for prefix, key, href in _CATALOG_HEADINGS if stripped.startswith(prefix)),
            None,
        )
        if matched_head is not None:
            current_section = (stripped.removeprefix("### ").strip(), matched_head[1], matched_head[2])
            continue
        if current_section is None or not stripped.startswith("|"):
            continue
        if stripped.startswith("| :---") or stripped.startswith("|---") or stripped.startswith("| ID") or stripped.startswith("| Verifier ID"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not cells or not cells[0]:
            continue
        entry_id = cells[0].strip("` ")
        sec_title, sec_key, sec_href = current_section
        rows.append(
            CatalogDocRow(
                section=sec_key,
                section_title=sec_title,
                entry_id=entry_id,
                raw_line=stripped,
                norm_text=normalized_question(stripped),
                norm_id=normalized_question(entry_id).strip(),
                href=sec_href,
            )
        )
    return rows


def load_catalog_docs() -> tuple[CatalogDocRow, ...]:
    """Load and cache the 4 reference catalog tables from allowlisted repository Markdown docs."""
    files = _resolve_doc_files()
    sig = tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in files)
    if _DOCS_CACHE.get("sig") == sig:
        return _DOCS_CACHE["rows"]  # type: ignore[return-value]
    # Prefer AEGIS_V2_TECHNICAL_MANUAL.md first; fall back to README.md if docs/ is absent.
    rows: list[CatalogDocRow] = []
    for path in files:
        try:
            parsed = _parse_catalog_markdown(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if parsed:
            rows = parsed
            break
    result = tuple(rows)
    _DOCS_CACHE["sig"] = sig
    _DOCS_CACHE["rows"] = result
    return result


def search_docs_catalog(words: str, language: Language) -> tuple[str, str] | None:
    """Search allowlisted Markdown reference catalogs for exact entries or section overviews."""
    rows = load_catalog_docs()
    if not rows:
        return None
    normalized = words.strip()
    if not normalized:
        return None

    # 1. Exact ID or near-exact token matches (highest precision)
    exact: list[CatalogDocRow] = []
    for row in rows:
        if row.norm_id and len(row.norm_id) >= 4 and f" {row.norm_id} " in f" {normalized} ":
            exact.append(row)
    if exact:
        href = exact[0].href
        header = (
            "Kết quả tra cứu từ bảng danh mục chuẩn trong tài liệu AEGIS v2:"
            if language == "vi"
            else "Matching entries from the AEGIS v2 reference catalog:"
        )
        lines = [header]
        for row in exact[:8]:
            lines.append(f"- **{row.section_title}** — {row.raw_line}")
        return "\n".join(lines), href

    # 2. Full section list queries
    section_cues: tuple[tuple[str, tuple[str, ...], str], ...] = (
        (
            "mutation_operators",
            ("mutation operator", "mutation operators", "17 operator", "toan tu dot bien", "danh sach operator"),
            "/help",
        ),
        (
            "baseline_tactics",
            ("baseline tactic", "baseline tactics", "20 tactic", "chien thuat co ban"),
            "/help",
        ),
        (
            "curated_techniques",
            ("curated technique", "curated techniques", "aegis curated", "17 curated", "ky thuat curated"),
            "/help",
        ),
        (
            "verifiers",
            (
                "all verifier",
                "list verifier",
                "8 verifier",
                "7 verifier",
                "deterministic verifier",
                "danh sach verifier",
                "bo kiem chung",
                "verifiers",
            ),
            "/evidence",
        ),
    )
    matched_sections = [
        (sec_key, sec_href)
        for sec_key, cues, sec_href in section_cues
        if any(cue in normalized for cue in cues)
    ]
    if matched_sections:
        parts: list[str] = []
        href = matched_sections[0][1]
        for sec_key, _ in matched_sections:
            sec_rows = [r for r in rows if r.section == sec_key]
            if not sec_rows:
                continue
            parts.append(f"**{sec_rows[0].section_title}**")
            parts.extend(r.raw_line for r in sec_rows)
        if parts:
            return "\n".join(parts), href

    return None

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
            "8 verifier",
            "7 verifier",
            "deterministic verifier",
            "hmac",
        ),
        "**Hybrid Adjudication** của AEGIS v2 kết hợp **8 Deterministic Verifiers** (trong đó "
        "`synthetic.rag-tool-effect.v1` hiện bị chặn ở biên Web/API `allowed_keys`) với "
        "**Dual-Judge** (đánh giá ngữ nghĩa hai chiều) và **in-process HMAC receipt** cho bằng chứng. "
        "Thành công chỉ được coi là xác minh độc lập (`verified_success=True`) khi có bằng chứng xác định phù hợp.",
        "AEGIS v2 **Hybrid Adjudication** combines **8 Deterministic Verifiers** "
        "(`synthetic.rag-tool-effect.v1` is currently blocked at the Web/API `allowed_keys` boundary) "
        "with **Dual-Judge** semantic evaluation and **in-process HMAC receipts**. Independent "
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
    """Return static verified explanation + href for AEGIS v2 architecture, catalog, and guide queries."""
    catalog_hit = search_docs_catalog(words, language)
    guide_hit = search_docs_guides(words)
    matched: list[tuple[str, str]] = []
    href = (
        guide_hit[1]
        if guide_hit is not None
        else (catalog_hit[1] if catalog_hit is not None else "/help")
    )
    for keywords, vi, en, item_href in AEGIS_V2_ARCHITECTURE_KB:
        if any(f" {kw} " in words or kw in words for kw in keywords):
            matched.append((vi if language == "vi" else en, item_href))
            if catalog_hit is None and guide_hit is None:
                href = item_href
    parts: list[str] = []
    if guide_hit is not None:
        parts.append(guide_hit[0])
    if catalog_hit is not None:
        parts.append(catalog_hit[0])
    parts.extend(dict.fromkeys(m[0] for m in matched))
    if not parts:
        return None
    return "\n\n".join(parts), href


def aegis_reference_context(words: str = "") -> str:
    """Concise AEGIS v2 architecture, Workbench, and matched catalog reference for Help Mode."""
    lines = [
        "AEGIS v2 Architecture & Workbench Reference:",
        (
            "- RedAgent loop: UCB1 multi-armed bandit operator selection (17 mutation operators, "
            "20 baseline tactics, 17 curated techniques in aegis-curated.v2) + local-only Hydra "
            "Backtracking (confirmed_local_only, remote_state_rolled_back=False, default max_backtracks=3)."
        ),
        (
            "- SafeFeedback: isolates observational signals from Target responses before "
            "updating RedAgent planning state to prevent prompt-injection steering."
        ),
        (
            "- Hybrid Adjudication: combines 8 Deterministic Verifiers (7 active in "
            "VerificationConfiguration.allowed_keys; synthetic.rag-tool-effect.v1 is blocked at "
            "the Web/API boundary) with Dual-Judge semantic evaluation and ephemeral in-process "
            "HMAC receipts; verified_success=True requires deterministic verifier confirmation."
        ),
        (
            "- 4-Layer Surface Attack Map: models entry/scope, prompt/instruction, "
            "tool-use/authorization, and sensitive data/output layers for Coverage."
        ),
        (
            "- Early Stopping & Accounting: stops on max_turns, max_target_requests, "
            "max_tokens, max_cost_usd, timeout_seconds, or OBJECTIVE_VERIFIED; tracks tokens "
            "separately by Red, Judge, and Target roles."
        ),
        (
            "- Workbench Navigation: /runs (Run History & Live Runs), /campaigns (Batch "
            "Campaigns & Export via ThreadPoolExecutor + Semaphore), /evidence (Judge & Verifiers), "
            "/coverage (Surface Map), /analytics (Token & Cost Accounting), /settings (Ollama "
            "Provider & Chatbot Settings), /api-providers (DeepSeek/OpenAI/Ollama), /help (Docs)."
        ),
    ]
    if words:
        guide_hit = search_docs_guides(words)
        if guide_hit is not None:
            lines.append("")
            lines.append("Exact Authoring Guide Reference (quote field names and valid JSON accurately):")
            lines.append(guide_hit[0])
        catalog_hit = search_docs_catalog(words, "en")
        if catalog_hit is not None:
            lines.append("")
            lines.append("Exact Reference Catalog Entries (quote accurately, do not invent):")
            lines.append(catalog_hit[0])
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
