"""UTF-8 content helpers shared by the coding tools."""

import hashlib

from omniassistant.errors import ToolError


def decode_text(data: bytes) -> str:
    if b"\0" in data:
        raise ToolError("binary_file", "Binary files are not supported.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ToolError("encoding", "File is not valid UTF-8.") from error


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
