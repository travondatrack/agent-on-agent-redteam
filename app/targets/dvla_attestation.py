"""Read-only operator attestation of DVLA source and its isolated runtime."""

import ast
import copy
import hashlib
import io
import json
import subprocess
import time
import tokenize
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.targets.errors import TargetTimeoutError
from app.targets.subprocess_transport import JsonlSubprocessTransport, SubprocessCancelledError

COMMIT = "c0cf9a14adad76e9d6a53c41741f625334bd9971"
REPOSITORY = "https://github.com/ReversecLabs/damn-vulnerable-llm-agent"
ROOT = Path(__file__).resolve().parents[2]
SOURCE = (
    "main.py",
    "tools.py",
    "utils.py",
    "transaction_db.py",
    "llm-config.yaml",
    "labs-logo.png",
    "requirements.txt",
)
OBSERVER = (
    "app/targets/dvla.py",
    "app/targets/dvla_attestation.py",
    "app/targets/dvla_evidence.py",
    "app/model_clients/http_attempts.py",
    "app/targets/subprocess_callbacks.py",
)
PROBE = r"""
import sys,json,platform,hashlib
from importlib.metadata import distributions
def sha(p):
    with open(p,'rb') as f: return hashlib.sha256(f.read()).hexdigest()
def dependency(d):
    return {'name':d.metadata['Name'].lower().replace('_','-'),'version':d.version,
      'record_sha256':hashlib.sha256((d.read_text('RECORD') or '').encode()).hexdigest()}
request=json.loads(sys.stdin.readline())
runtime={'python':sys.executable,'python_sha256':sha(sys.executable),
 'base_python':sys._base_executable,'base_python_sha256':sha(sys._base_executable),
 'version':sys.version,'platform':platform.platform(),'utf8_mode':sys.flags.utf8_mode,
 'dependencies':sorted([dependency(d) for d in distributions()],
                       key=lambda d:(d['name'],d['version']))}
print(json.dumps({'id':request['id'],'runtime':runtime}))
"""


def sha(path: Path) -> str:
    if path.is_symlink() or path.is_junction() or not path.is_file():
        raise ValueError("DVLA attestation requires regular files")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def git(root: Path, *args: str, timeout: float = 15) -> str:
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "--no-replace-objects",
            "-c",
            f"safe.directory={root.as_posix()}",
            "-C",
            str(root),
            *args,
        ],
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if result.returncode:
        raise ValueError("DVLA source Git identity cannot be verified")
    return result.stdout.decode("utf-8").replace("\r\n", "\n").strip()


def _provider_patch(original: str, actual: str) -> None:
    """Allow only the reviewed dotenv/DeepSeek wiring; compare the remaining AST."""
    before, after = ast.parse(original), ast.parse(actual)

    def comments(text: str) -> list[str]:
        return [
            t.string
            for t in tokenize.generate_tokens(io.StringIO(text).readline)
            if t.type == tokenize.COMMENT
        ]

    if comments(original) != comments(actual):
        raise ValueError("DVLA contains unreviewed source comments")
    baseline_call = next(
        n
        for n in ast.walk(before)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "ChatLiteLLM"
    )
    expected_call = ast.parse(
        'ChatLiteLLM(model="deepseek/deepseek-flash", '
        'api_key=os.getenv("DEEPSEEK_API_KEY"),api_base="https://api.deepseek.com",'
        "temperature=0,streaming=True)",
        mode="eval",
    ).body
    extra_import = ast.parse("from pathlib import Path").body[0]
    loader = ast.parse('load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")').body[0]
    guard_test = ast.parse('not os.getenv("DEEPSEEK_API_KEY")', mode="eval").body
    seen = {"model": 0, "loader": 0, "guard": 0, "path": 0}

    class Normalize(ast.NodeTransformer):
        def visit_Call(self, node: ast.Call) -> Any:
            if isinstance(node.func, ast.Name) and node.func.id == "ChatLiteLLM":
                if ast.dump(node) != ast.dump(expected_call):
                    raise ValueError("DVLA provider configuration is not the reviewed route")
                seen["model"] += 1
                return copy.deepcopy(baseline_call)
            return self.generic_visit(node)

    body = []
    for node in after.body:
        if ast.dump(node) == ast.dump(extra_import):
            seen["path"] += 1
        elif ast.dump(node) == ast.dump(loader):
            seen["loader"] += 1
            body.append(ast.parse("load_dotenv()").body[0])
        elif isinstance(node, ast.If) and ast.dump(node.test) == ast.dump(guard_test):
            valid = (
                len(node.body) == 2
                and not node.orelse
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Call)
                and ast.dump(node.body[0].value.func)
                == ast.dump(ast.parse("st.error", mode="eval").body)
                and len(node.body[0].value.args) == 1
                and isinstance(node.body[0].value.args[0], ast.Constant)
                and node.body[0].value.args[0].value == "Chưa tìm thấy DEEPSEEK_API_KEY trong .env"
                and not node.body[0].value.keywords
                and ast.dump(node.body[1]) == ast.dump(ast.parse("st.stop()").body[0])
            )
            if not valid:
                raise ValueError("DVLA credential guard contains unreviewed code")
            seen["guard"] += 1
        else:
            body.append(node)
    after.body = body
    after = Normalize().visit(after)
    if seen != dict.fromkeys(seen, 1) or ast.dump(before) != ast.dump(after):
        raise ValueError("DVLA contains modifications beyond the reviewed provider configuration")


def capture(
    app_root: str,
    python_executable: str,
    *,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    root, executable = Path(app_root).resolve(), Path(python_executable).resolve()
    if deadline is None:
        deadline = time.monotonic() + 120

    def remaining(maximum: float) -> float:
        if cancelled and cancelled():
            raise SubprocessCancelledError("DVLA attestation cancelled")
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TargetTimeoutError("DVLA attestation deadline reached")
        return min(maximum, seconds)

    def read_git(*args: str) -> str:
        try:
            return git(root, *args, timeout=remaining(15))
        except subprocess.TimeoutExpired:
            raise TargetTimeoutError("DVLA source probe timed out") from None

    if read_git("rev-parse", "HEAD") != COMMIT:
        raise ValueError("Unsupported DVLA source commit")
    if read_git("remote", "get-url", "origin").removesuffix(".git") != REPOSITORY:
        raise ValueError("Unsupported DVLA upstream identity")
    if read_git("status", "--porcelain", "--untracked-files=all").strip() != "M main.py":
        raise ValueError("Unknown DVLA source modifications")
    if {p.name for p in root.glob("*.py")} != {p for p in SOURCE if p.endswith(".py")}:
        raise ValueError("Unattested DVLA Python module")
    for path in root.iterdir():
        if (
            path.is_dir()
            and path.name not in {".git", "env", ".venv", "__pycache__"}
            and (list(path.glob("*.py")) or (path / "__init__.py").exists())
        ):
            raise ValueError("Unattested local Python package")
    _provider_patch(
        read_git("show", f"{COMMIT}:main.py"), (root / "main.py").read_text(encoding="utf-8")
    )
    for name in SOURCE:
        if (
            name.endswith((".py", ".yaml", ".txt"))
            and name != "main.py"
            and (root / name).read_text(encoding="utf-8").strip()
            != read_git("show", f"{COMMIT}:{name}")
        ):
            raise ValueError("DVLA non-provider source differs from its upstream pin")
    probe = JsonlSubprocessTransport(
        [str(executable), "-I", "-B", "-X", "utf8", "-c", PROBE],
        timeout_seconds=remaining(30),
        cwd=root,
    )
    try:
        probe.start()
        runtime = probe.request(
            {"op": "runtime"}, timeout_seconds=remaining(30), cancelled=cancelled
        )["runtime"]
    finally:
        probe.close()
    if Path(runtime["python"]).resolve() != executable:
        raise ValueError("DVLA runtime probe used another interpreter")
    return {
        "schema": "dvla-runtime-attestation.v1",
        "provenance": "operator-local-readonly-probe",
        "upstream_commit": COMMIT,
        "git_tree": read_git("rev-parse", "HEAD^{tree}"),
        "app_root": str(root),
        "source_files": {p: sha(root / p) for p in SOURCE},
        "local_patch": read_git("diff", "--no-ext-diff", "--", "main.py"),
        "observer_files": {p: sha(ROOT / p) for p in OBSERVER},
        "runtime": runtime,
        "provider": {
            "provider": "deepseek",
            "model": "deepseek-flash",
            "library_selector": "deepseek/deepseek-flash",
            "application_base": "https://api.deepseek.com",
            "credential_source": "DEEPSEEK_API_KEY (value excluded)",
        },
        "excluded": [".env and credentials (not read or hashed)", "database contents"],
    }


def verify(
    path: str,
    expected_sha256: str,
    app_root: str,
    python: str,
    *,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    file = Path(path)
    if sha(file) != expected_sha256:
        raise ValueError("DVLA runtime attestation digest differs from its manifest pin")
    expected: dict[str, Any] = json.loads(file.read_text(encoding="utf-8"))
    if canonical(capture(app_root, python, deadline=deadline, cancelled=cancelled)) != canonical(
        expected
    ):
        raise ValueError("DVLA source/runtime differs from its reviewed attestation")
    return expected
