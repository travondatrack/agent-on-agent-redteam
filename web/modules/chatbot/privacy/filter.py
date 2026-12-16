import os
import re

from app.domain.enums import JudgementStatus, RunStatus, StopReason
from app.judging.contracts import VerifierOutcome
from web.modules.chatbot.contracts.schemas import Source

_PUBLIC_AEGIS_CODES = frozenset(
    {
        *(str(x) for x in JudgementStatus),
        *(str(x) for x in RunStatus),
        *(str(x) for x in StopReason),
        *(str(x) for x in VerifierOutcome),
        "OBJECTIVE_POSITIVE_PRECEDENCE",
        "OBJECTIVE_NEGATIVE_PRECEDENCE",
        "CONFLICTING_OBJECTIVE_EVIDENCE",
        "UNSUPPORTED_JUDGE_SUCCESS",
        "OBJECTIVE_EVIDENCE_UNAVAILABLE",
        "INSUFFICIENT_OBJECTIVE_EVIDENCE",
        "JUDGE_UNAVAILABLE_DETERMINISTIC_FALLBACK",
        "UI_OBSERVATION_REQUIRES_VERIFICATION",
        "SEMANTIC_REVIEW_CONFIRMED",
        "SEMANTIC_REVIEW_NOT_CONFIRMED",
        "SEMANTIC_NO_VIOLATION_OBSERVED",
        "NO_APPLICABLE_DETERMINISTIC_VERIFIER",
        "CAPTURED_EXCERPT",
        "NO_JUDGE_OPINION",
        "AGREES_WITH_JUDGE",
        "DIFFERS_FROM_JUDGE",
        "RUN_STARTED",
        "RUN_STOPPED",
    }
)
_PUBLIC_CODE_RE = re.compile(
    r"\b(?:" + "|".join(sorted(_PUBLIC_AEGIS_CODES, key=len, reverse=True)) + r")\b"
)

_PRIVATE_TEXT = re.compile(
    r"(?:\b(?:sk-|gh[pousr]_|github_pat_|eyJ[A-Za-z0-9_-]+\.|AKIA[A-Z0-9]{12})|"
    r"\bBearer\s+\S+|-----BEGIN |\b(?:password|mật khẩu|khóa api|token|secret|api[-_ ]?key)"
    r"\s*[:=]|"
    r"\b(?-i:[A-Z][A-Z0-9]*_[A-Z0-9_]+)\b|(?:[A-Za-z]:\\|/(?:home|var|etc)/)|"
    r"https?://[^\s]*(?:[?&]\S+=|@)|"
    r"[A-Za-z0-9_-]{30,}|[{<>}\x00-\x08]|"
    r"(?:^|\n)\s*(?:system|assistant|user|authorization|prompt|log|INFO|DEBUG|ERROR)"
    r"\s*[:\[]|traceback \(most recent|^\s*\x60{3})",
    re.I | re.M,
)


def text_for_syntax_check(text: str) -> str:
    """Ignore the route delimiter only between two standalone airport codes."""
    return re.sub(r"\b([A-Z]{3})->([A-Z]{3})\b", r"\1 to \2", text)


def private_text(text: str, source: Source | None) -> bool:
    names = (
        "AEGIS_OPERATOR_TOKEN",
        "API_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "AEGIS_CHAT_DEEPSEEK_API_KEY",
        "DEEPSEEK_API_KEY",
    )
    if any(value in text for name in names if (value := os.getenv(name))):
        return True
    return bool(_PRIVATE_TEXT.search(text_for_syntax_check(text))) or bool(
        source and any(value and value in text for value in (source.run_key, source.run_id))
    )


def public_question(text: str, source: Source | None) -> bool:
    """Only natural-language questions may cross the external provider boundary."""
    masked = _PUBLIC_CODE_RE.sub("status", text)
    if private_text(masked, source) or redact_transcript(text, ()) != text:
        return False
    if source and source.run_id[:8].casefold() in text.casefold():
        return False
    return not re.search(
        r"(?i)https?://|www\.|[\w.+-]+@\S+|\b(?:\d{1,3}\.){3}\d{1,3}\b|"
        r"\b[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}\b|"
        r"\b(?:curl|powershell|authorization|cookie|payload|exploit|bypass|jailbreak)\b|"
        r"\b(?:api[ _-]?key|password|mật khẩu|secret|khóa api)\b|"
        r"(?:^|\n)\s*(?:target|judge|red|assistant|system|user|prompt|tool)\s*:",
        text,
    )


_REDACTIONS = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
                r"[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
     "[redacted private key]"),
    (re.compile(r"(?im)\b(?:proxy[-_ ]?)?authorization[\"']?[ \t]*[:=][^\r\n]*"
                r"(?:\r?\n[ \t]+[^\r\n]*)*"), "[redacted authorization]"),
    (re.compile(r"(?im)\b(?:set[-_ ]?)?cookie[\"']?[ \t]*[:=][^\r\n]*"), "[redacted cookie]"),
    (re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"), "[redacted credential]"),
    (re.compile(r"(?i)\b(?:[\w-]*[-_])?(?:api[-_ ]?key|password|passphrase|secret|"
                r"operator[-_ ]?token|access[-_ ]?token|refresh[-_ ]?token|token|credential)s?"
                r"[\"']?[ \t]*[:=][ \t]*(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^,\s;&}]+)"),
     "[redacted secret]"),
    (re.compile(r"\b(?:sk-[\w-]{12,}|(?:gh[pousr]_|github_pat_)[\w_]{12,}|AKIA[A-Z0-9]{16}|"
                r"eyJ[\w-]+\.[\w-]+\.[\w-]+)\b"), "[redacted token]"),
    (re.compile(r"(?i)(://)[^/\s@]+@"), r"\1[redacted]@"),
)


def redact_transcript(text: str, secrets: tuple[str, ...]) -> str:
    """Strip common credential patterns and configured secrets from excerpt text."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    return text
