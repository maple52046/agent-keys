import contextlib
import os
import tempfile
from pathlib import Path

from .errors import AgentKeysError
from .paths import ensure_private_dir


def write_private(path: Path, data: bytes) -> None:
    """Atomically write a file readable only by the owner."""
    ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def read_private(path: Path) -> bytes:
    """Read a secret-bearing file, refusing one that other users can read."""
    mode = path.stat().st_mode
    if mode & 0o077:
        raise AgentKeysError(f"{path} is readable by other users; run: chmod 600 {path}")
    return path.read_bytes()


def memory_fs_type(path: Path) -> str | None:
    """Return the filesystem type of the mount that holds `path`, or None when it cannot be determined."""
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return None
    target = str(path.resolve())
    best, fstype = "", None
    for line in lines:
        left, _, right = line.partition(" - ")
        fields = left.split()
        if len(fields) < 5 or not right:
            continue
        mount_point = fields[4].replace("\\040", " ")
        if (target == mount_point or target.startswith(mount_point.rstrip("/") + "/")) and len(mount_point) >= len(
            best
        ):
            best, fstype = mount_point, right.split()[0]
    return fstype


def ensure_memory_dir(path: Path) -> Path:
    """Create a private directory and refuse to use it unless it lives in memory (tmpfs or ramfs)."""
    ensure_private_dir(path)
    if os.environ.get("AGENT_KEYS_ALLOW_DISK_RUNTIME") == "1":
        return path
    fstype = memory_fs_type(path)
    if fstype not in ("tmpfs", "ramfs"):
        raise AgentKeysError(
            f"{path} is not on tmpfs (found {fstype or 'unknown'}); refusing to place secrets there. "
            "Set XDG_RUNTIME_DIR or AGENT_KEYS_RUNTIME_DIR to a tmpfs directory."
        )
    return path
