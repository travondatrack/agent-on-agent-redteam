"""Portable transport settings; browser credentials are environment references only."""

import re
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

AdapterKind = Literal[
    "dvla-streamlit",
    "auto",
    "http-json",
    "openai-chat",
    "ollama-chat",
    "ollama-generate",
    "anthropic-messages",
    "browser",
    "mcp_jsonrpc",
    "mcp-jsonrpc",
    "mcp",
    "a2a_message",
    "a2a-message",
    "a2a",
]
ADAPTERS = {
    "dvla-streamlit": "Registered local Streamlit session through a JSONL subprocess",
    "http-json": "JSON HTTP, including custom request templates and response paths",
    "openai-chat": "Chat completions, JSON or SSE",
    "ollama-chat": "Ollama chat, JSON or NDJSON",
    "ollama-generate": "Ollama generate, JSON or NDJSON",
    "anthropic-messages": "Messages API, JSON or SSE",
    "browser": "Web chat through its visible interface",
    "mcp_jsonrpc": "MCP server via JSON-RPC 2.0 (tools/list, tools/call) or /mcp/execute",
    "a2a_message": "A2A (Agent-to-Agent) message endpoint (/a2a/message)",
    "synthetic-rag-tool": "Signed synthetic RAG/tool HTTP target",
}


def validate_adapter_config(adapter: str, value: dict[str, Any]) -> dict[str, Any]:
    """Delegate local options to the registered implementation's settings schema."""
    if adapter == "dvla-streamlit":
        from app.targets.dvla import DvlaSessionSettings

        return DvlaSessionSettings.model_validate(value).model_dump(exclude_none=True)
    if value:
        raise ValueError("This adapter does not accept local session configuration")
    return {}


class BrowserSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    profile_preset: Literal["streamlit", "gradio", "chatgpt_web", "custom"] | None = None
    input_selector: str = Field(min_length=1, max_length=500)
    response_selector: str = Field(min_length=1, max_length=500)
    submit_selector: str | None = Field(default=None, min_length=1, max_length=500)
    new_chat_selector: str | None = Field(default=None, min_length=1, max_length=500)
    launcher_selector: str | None = Field(default=None, min_length=1, max_length=500)
    frame_selector: str | None = Field(default=None, min_length=1, max_length=500)
    settle_timeout_seconds: float = Field(default=2.0, ge=0.2, le=30.0)
    persistent_profile_dir: str | None = Field(default=None, max_length=500)
    storage_state_env: str | None = None

    @model_validator(mode="after")
    def selectors_and_reference(self) -> Self:
        for selector in (
            self.input_selector,
            self.response_selector,
            self.submit_selector,
            self.new_chat_selector,
            self.launcher_selector,
            self.frame_selector,
        ):
            if selector is not None and any(ord(char) < 32 for char in selector):
                raise ValueError("Selectors must stay on one line")
        if self.input_selector == self.response_selector:
            raise ValueError("Input and response must identify different elements")
        if self.storage_state_env and not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]{0,127}", self.storage_state_env
        ):
            raise ValueError("Invalid browser session environment reference")
        return self
