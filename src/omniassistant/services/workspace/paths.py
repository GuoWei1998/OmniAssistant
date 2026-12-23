"""Path boundaries and bounded regular-file access for workspace adapters."""

import os
import stat
from pathlib import Path, PurePosixPath

from omniassistant.errors import ToolError

SKIP_DIRECTORIES = {".git", ".venv", ".omniassistant", "__pycache__"}


def remote_path(value: str, *, allow_root: bool = False) -> str:
    path = PurePosixPath(value)
    if (
        not value
        or "\0" in value
        or "\\" in value
        or path.is_absolute()
        or ".." in path.parts
        or any(
            part in SKIP_DIRECTORIES or part == ".env" or part.startswith(".env.")
            for part in path.parts
        )
        or (path == PurePosixPath(".") and not allow_root)
    ):
        raise ToolError("path_denied", "Use a permitted relative sandbox path.")
    return path.as_posix()


def resolve_path(workspace: Path, value: str) -> Path:
    path = Path(value)
    if path.is_absolute() or "\0" in value:
        raise ToolError("path_denied", "Use a relative workspace path.")
    try:
        target = (workspace / path).resolve()
    except (OSError, RuntimeError) as error:
        raise ToolError("path_denied", "Cannot resolve this path.") from error
    if not target.is_relative_to(workspace):
        raise ToolError("path_denied", "Path escapes the workspace.")
    return target


def read_bytes(path: Path, limit: int) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ToolError("not_regular", "Only regular files are supported.")
        if info.st_size > limit:
            raise ToolError("file_too_large", f"File exceeds {limit} bytes.")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ToolError("file_too_large", f"File exceeds {limit} bytes.")
    return data
