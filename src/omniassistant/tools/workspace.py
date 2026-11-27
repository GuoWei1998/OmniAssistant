"""Workspace paths and bounded regular-file access for trusted repositories."""

import hashlib
import os
import stat
from pathlib import Path, PurePosixPath

from omniassistant.errors import ToolError

SKIP_DIRECTORIES = {".git", ".venv", ".omniassistant", "__pycache__"}


def remote_path(value: str, *, allow_root: bool = False) -> str:
    """Use the worker's POSIX paths and keep local secrets out of file transfers."""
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
    # O_NONBLOCK avoids hanging on a FIFO swapped in between stat and open.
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


def decode_text(data: bytes) -> str:
    if b"\0" in data:
        raise ToolError("binary_file", "Binary files are not supported.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ToolError("encoding", "File is not valid UTF-8.") from error


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
