import os
import re

from web.chat_contracts import Source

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
