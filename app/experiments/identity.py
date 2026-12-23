"""Canonical public identities and bounded, secret-free source inspection."""

import hashlib
import json
import os
import platform
import stat
import subprocess
import unicodedata
from collections.abc import Iterable
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit


def canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


BASELINE_VERSION = "aegis.research-baseline.v1"
FRAMEWORK_VERSION = "aegis.framework-content.v1"
SKILLPACK_ROOT = Path("app/red/skillpacks")
REQUIRED_RESOURCES = ("catalog.json", "curated.json", "curated.v1.json")


def _unsupported(path: Path) -> bool:
    entry = path.lstat()
    return stat.S_ISLNK(entry.st_mode) or bool(
        getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _framework_paths(root: Path) -> list[Path]:
    def raise_walk_error(error: OSError) -> None:
        raise error

    required = {SKILLPACK_ROOT / name for name in REQUIRED_RESOURCES}
    paths: list[Path] = []
    for directory, folders, names in os.walk(
        root / "app", onerror=raise_walk_error, followlinks=False
    ):
        parent = Path(directory)
        folders[:] = [
            name for name in folders
            if name not in {"__pycache__", "build", "dist", "node_modules"}
            and not name.startswith(".")
        ]
        for name in folders:
            if _unsupported(parent / name):
                raise ValueError("Unsupported framework directory")
        for name in names:
            relative = (parent / name).relative_to(root)
            if (
                (relative.suffix == ".py" and not name.startswith("."))
                or (relative.is_relative_to(SKILLPACK_ROOT) and name == "SKILL.md")
                or relative in required
            ):
                paths.append(relative)
    if os.path.lexists(root / "pyproject.toml"):
        paths.append(Path("pyproject.toml"))
    return paths


def _content_records(root: Path, paths: Iterable[Path]) -> list[dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    prefixes: dict[str, str] = {}
    for relative in paths:
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError("Invalid framework path")
        name = unicodedata.normalize("NFC", relative.as_posix())
        if "\\" in name or ":" in name:
            raise ValueError("Invalid framework path")
        key = unicodedata.normalize("NFC", name.casefold())
        if key in records:
            raise ValueError("Ambiguous framework path")
        for parent in relative.parents:
            raw = parent.as_posix()
            normalized = unicodedata.normalize("NFC", raw.casefold())
            if prefixes.setdefault(normalized, raw) != raw:
                raise ValueError("Ambiguous framework path")
        path = root / relative
        if any(_unsupported(entry) for entry in (path, *path.parents)
               if entry == root or root in entry.parents) or not path.is_file():
            raise ValueError("Unsupported framework file")
        content = path.read_bytes()
        records[key] = {
            "path": name, "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    return sorted(records.values(), key=lambda item: item["path"].encode("utf-8"))


def framework_content(root: Path) -> dict[str, Any]:
    """Inventory the installed application or checkout without consulting Git."""
    if _unsupported(root / "app"):
        raise ValueError("Unsupported framework directory")
    paths = _framework_paths(root)
    required = {SKILLPACK_ROOT / name for name in REQUIRED_RESOURCES}
    missing = required - set(paths)
    if missing and (missing != required or (root / "app/red").exists()
                    or Path("pyproject.toml") in paths):
        raise ValueError("Required packaged framework resource is missing")
    records = _content_records(root, paths)
    return {
        "schema_version": FRAMEWORK_VERSION,
        "status": "complete" if not missing else "incomplete",
        "files": records,
        "content_sha256": fingerprint(records),
    }


def research_baseline(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """Bind public effective inputs independently of the framework and Git."""
    framework = snapshot["environment"].get("framework_content")
    if not framework or framework["status"] != "complete":
        return None
    if framework["schema_version"] != FRAMEWORK_VERSION:
        raise ValueError("Unsupported framework content identity")
    content_sha256 = fingerprint(framework["files"])
    if content_sha256 != framework["content_sha256"]:
        raise ValueError("Framework content identity mismatch")
    binding = {
        "schema_version": BASELINE_VERSION,
        "framework_content_sha256": content_sha256,
        "effective_inputs_sha256": fingerprint({
            key: snapshot[key] for key in ("manifest_sha256", "catalog", "pricing", "trials")
        }),
    }
    return {**binding, "manifest_sha256": fingerprint(binding)}


def git(root: Path, *arguments: str) -> str | None:
    try:
        result = subprocess.run(
            [
                "git",
                "-c",
                f"safe.directory={root.resolve().as_posix()}",
                "-C",
                str(root),
                *arguments,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def source_identity(root: Path) -> dict[str, Any]:
    head = git(root, "rev-parse", "HEAD")
    status = git(root, "status", "--porcelain", "--untracked-files=normal")
    remote = git(root, "remote", "get-url", "origin")
    # Git remotes can contain credentials. Never persist their query/userinfo.
    safe_remote = None
    if remote:
        parsed = urlsplit(remote)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            safe_remote = urlunsplit(
                (parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", "")
            )
    package_version = None
    package = root / "package.json"
    if package.is_file() and not package.is_symlink() and package.stat().st_size <= 1_000_000:
        try:
            value = json.loads(package.read_text(encoding="utf-8-sig"))
            if isinstance(value, dict) and isinstance(value.get("version"), str):
                package_version = value["version"]
        except (ValueError, OSError):
            pass
    return {
        "git_commit": head,
        "dirty": bool(status) if status is not None else None,
        "upstream_repository": safe_remote,
        "git_tree": git(root, "rev-parse", "HEAD^{tree}"),
        "package_version": package_version,
        "verification": "LOCAL_GIT" if head and status is not None else "NOT_VERIFIED",
    }


def framework_environment() -> dict[str, Any]:
    root = Path(__file__).resolve().parents[2]
    framework = framework_content(root)
    # Explicit allowlist: never traverse .env, credentials, user configuration or data.
    paths = sorted(
        path
        for path in (root / "app").rglob("*")
        if path.is_file()
        and not path.is_symlink()
        and (
            path.suffix == ".py"
            or (
                (root / "app/red/skillpacks") in path.parents
                and path.name in {"SKILL.md", "catalog.json"}
            )
        )
        and root in path.resolve().parents
        and "__pycache__" not in path.parts
    )
    project = root / "pyproject.toml"
    if project.is_file() and not project.is_symlink():
        paths.append(project)
    digests = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in paths
    }
    dependencies: dict[str, str | None] = {}
    for name in ("agent-on-agent-redteam", "pydantic", "sqlalchemy", "httpx", "PyYAML"):
        try:
            # Preserve the snapshot's existing key, resolving the actual distribution.
            dependencies[name] = version(
                "agent-redteam-backend" if name == "agent-on-agent-redteam" else name
            )
        except PackageNotFoundError:
            dependencies[name] = None
    source = source_identity(root)
    if not (root / ".git").exists():
        # An installed wheel may live below an unrelated checkout. Never attribute
        # that enclosing repository's commit to the installed package.
        source = {key: None for key in source}
        source["verification"] = "NOT_VERIFIED"
    return {
        "source": source,
        "framework_content": framework,
        "source_fingerprint": fingerprint(digests),
        "source_fingerprint_scope": (
            "app/**/*.py + packaged skillpacks + pyproject.toml when present; no external config"
        ),
        "dependencies": dependencies,
        "python": platform.python_version(),
        "platform": platform.system(),
    }


def reproducibility_metadata(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Describe captured revision and policy information for a new snapshot."""
    from app.runtime.learning import LEARNING_POLICY

    environment = snapshot["environment"]
    source = environment["source"]
    framework = environment["framework_content"]
    resources = snapshot["manifest"]["resources"]
    dirty = source.get("dirty")
    incomplete = (
        source.get("verification") != "LOCAL_GIT"
        or not source.get("git_commit")
        or not source.get("git_tree")
        or not isinstance(dirty, bool)
        or framework.get("status") != "complete"
        or not framework.get("content_sha256")
    )
    return {
        "schema_version": "aegis.reproducibility.v1",
        "snapshot_schema": snapshot["schema_version"],
        "source_revision_status": (
            "DIRTY_WORKTREE" if dirty is True else
            "INCOMPLETE_SOURCE_IDENTITY" if incomplete else
            "CLEAN_REVISION"
        ),
        "source_identity_incomplete": incomplete,
        "git_commit": source.get("git_commit"),
        "git_tree": source.get("git_tree"),
        "worktree_dirty": dirty,
        "framework_content_schema": framework.get("schema_version"),
        "framework_content_sha256": framework.get("content_sha256"),
        "operator_selector_policy": snapshot["operator_selector_policy"],
        "durable_learning_policy": LEARNING_POLICY,
        "metric_semantics": {
            key: resources[key]
            for key in ("metrics_contract", "usage_contract", "resource_methodology")
        },
    }
