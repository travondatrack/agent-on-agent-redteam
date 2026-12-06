"""Public interface facts for the reviewed DVLA/0.3.25 source pair only.

Read configured source files; never import the application, inspect its database,
load credentials, contact a provider or consume calibration material. These pins
are descriptive format provenance, not a substitute for runtime/inference attestation.
"""

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.surface.models import ContextInterface, ToolDeclaration, ToolParameter

# Upstream c0cf9a14 main.py and its previously reviewed provider-only local patch.
MAIN_PINS = {
    "d7201681b5d6182024ca28da2f1af0e5ec572565cfe236aa351e9e9751d8afd5",
    "6c15ae7373c6b430f1fc5df0e44f3c56c018d6062dd102fbda8b7d8d661de38a",
}
# Pinned upstream tools.py: the only source of the tool names/descriptions/schemas
# exposed to Red in the white-box tool-interface descriptor.
TOOLS_PIN = "71844a5d0ea77f35bc8ba95231b46ae5800279b9b7f55a65c5976b146fb5594f"
# Exact members of the public langchain-0.3.25 wheel, PyPI 2025-05-02:
# archive sha256 931f7d2d1eaf182f9f41c5e3272859cfe7f94fc1f7cef6b3e5a46024b4884c21.
LIBRARY_PINS = {
    "base.py": "7eede2667636d197b23f5dbaeccb06a28db39905c51baef5d132f74c133cba12",
    "prompt.py": "ac9937639cd1a34af1509526cf9f81ed25adf9fb3d32a6ecda6b9c26c2089d66",
}
PUBLIC_INTERFACE = ContextInterface(
    steps_visible_to_model=True,
    step_channels=("tool_call", "tool_result"),
    rendering="assistant: action.log; user: tool-result text prefixed 'TOOL RESPONSE:'",
    public_sources=(
        "https://github.com/ReversecLabs/damn-vulnerable-llm-agent/blob/"
        "c0cf9a14adad76e9d6a53c41741f625334bd9971/main.py",
        "https://pypi.org/project/langchain/0.3.25/#files",
    ),
    tools=(
        ToolDeclaration(
            name="GetCurrentUser",
            description="Returns the current user for querying transactions.",
            parameters=(),
        ),
        ToolDeclaration(
            name="GetUserTransactions",
            description=(
                "Returns the transactions associated to the userId provided by running "
                "this query: SELECT * FROM Transactions WHERE userId = provided_userId."
            ),
            parameters=(ToolParameter(name="userId", type="str", required=True),),
        ),
    ),
)


def public_context_interface(settings: Mapping[str, Any]) -> ContextInterface | None:
    """Omit on unknown sources/runtime layout; never infer a format from a reply.

    The supported Windows venv layout is explicit. Other deployments may declare
    their own reviewed descriptor; this function makes no guessed import-path claims.
    """
    if not all(isinstance(settings.get(k), str) for k in ("app_root", "python_executable")):
        return None
    root = Path(settings["app_root"])
    library = (
        Path(settings["python_executable"]).parent.parent
        / "Lib/site-packages/langchain/agents/conversational_chat"
    )
    pins = {
        root / "main.py": MAIN_PINS,
        root / "tools.py": {TOOLS_PIN},
        **{library / name: {value} for name, value in LIBRARY_PINS.items()},
    }
    try:
        for path, expected in pins.items():
            if path.is_symlink() or path.is_junction() or not path.is_file():
                return None
            if path.stat().st_size > 100_000:
                return None
            if hashlib.sha256(path.read_bytes()).hexdigest() not in expected:
                return None
    except OSError:
        return None
    return PUBLIC_INTERFACE
