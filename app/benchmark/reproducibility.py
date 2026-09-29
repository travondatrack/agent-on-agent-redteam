import hashlib
import subprocess
from pathlib import Path

from app.benchmark.models import ConfigurationIdentity, ProjectRevision


def configuration_identity(path: Path, *, root: Path | None = None) -> ConfigurationIdentity:
    """Identify exact configuration bytes without embedding possibly sensitive contents."""
    resolved = path.resolve()
    base = (root or Path.cwd()).resolve()
    try:
        display_path = resolved.relative_to(base).as_posix()
    except ValueError:
        display_path = resolved.name
    return ConfigurationIdentity(
        path=display_path,
        sha256=hashlib.sha256(resolved.read_bytes()).hexdigest(),
    )


def detect_project_revision(root: Path) -> ProjectRevision | None:
    """Return truthful Git HEAD and dirty state; dirty trees are not exact snapshots."""
    try:
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=normal"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    revision = head.stdout.strip()
    if head.returncode != 0 or status.returncode != 0 or len(revision) != 40:
        return None
    return ProjectRevision(git_head=revision, dirty=bool(status.stdout.strip()))
