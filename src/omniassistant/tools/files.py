"""Bounded UTF-8 file tools, with optimistic concurrency on writes."""

import asyncio
import difflib
import os
import tempfile
from pathlib import Path

from omniassistant.errors import ToolError
from omniassistant.models import ToolContext, ToolOutput, ToolSchema
from omniassistant.tools.base import PreparedOperation, Tool, parameters
from omniassistant.tools.workspace import content_hash, decode_text, read_bytes, resolve_path

PATH = {"type": "string", "minLength": 1, "description": "Relative workspace path"}
SKIP_DIRECTORIES = {".git", ".venv", ".omniassistant", "__pycache__"}


class ReadFile(Tool):
    schema = ToolSchema(
        "read_file",
        "Read UTF-8 text with line numbers and a SHA-256 of the complete file.",
        parameters(
            {
                "path": PATH,
                "start_line": {"type": "integer", "minimum": 1},
                "max_lines": {"type": "integer", "minimum": 1, "maximum": 2000},
            },
            ["path"],
        ),
    )

    async def execute(self, arguments: dict, context: ToolContext) -> ToolOutput:
        path = resolve_path(context.workspace, arguments["path"])
        data = read_bytes(path, context.max_file_bytes)
        lines = decode_text(data).splitlines()
        start = arguments.get("start_line", 1) - 1
        end = start + arguments.get("max_lines", 200)
        selected = lines[start:end]
        return ToolOutput(
            {
                "path": str(path.relative_to(context.workspace)),
                "sha256": content_hash(data),
                "total_lines": len(lines),
                "text": "\n".join(
                    f"{number}: {line}" for number, line in enumerate(selected, start + 1)
                ),
            },
            truncated=start > 0 or end < len(lines),
        )


class WriteFile(Tool):
    requires_approval = True
    schema = ToolSchema(
        "write_file",
        "Create or replace a UTF-8 file. Read existing files first and supply their sha256 as "
        "expected_hash. Every write needs approval; parent directories must already exist.",
        parameters(
            {
                "path": PATH,
                "content": {"type": "string"},
                "expected_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
            },
            ["path", "content"],
        ),
    )

    @staticmethod
    def _check(arguments: dict, context: ToolContext) -> tuple[Path, bytes, str]:
        target = resolve_path(context.workspace, arguments["path"])
        data = arguments["content"].encode("utf-8")
        if len(data) > context.max_file_bytes:
            raise ToolError("file_too_large", "New content exceeds the file size limit.")
        if "\0" in arguments["content"]:
            raise ToolError("binary_file", "Binary content is not supported.")
        if not target.parent.is_dir():
            raise ToolError(
                "missing_parent", "Create parent directories through an approved command."
            )
        old = ""
        if target.exists():
            existing = read_bytes(target, context.max_file_bytes)
            old = decode_text(existing)
            if arguments.get("expected_hash") != content_hash(existing):
                raise ToolError("file_conflict", "Read the current file and use its sha256.")
        elif arguments.get("expected_hash") is not None:
            raise ToolError("file_conflict", "The previously read file no longer exists.")
        return target, data, old

    def prepare(self, arguments: dict, context: ToolContext) -> PreparedOperation:
        target, _, old = self._check(arguments, context)
        diff = "".join(
            difflib.unified_diff(
                old.splitlines(keepends=True),
                arguments["content"].splitlines(keepends=True),
                fromfile=arguments["path"],
                tofile=arguments["path"],
            )
        )
        return PreparedOperation(f"Target: {target}\n{diff}", (str(target), target.exists(), old))

    async def execute(self, arguments: dict, context: ToolContext) -> ToolOutput:
        target, data, _ = self._check(arguments, context)
        mode = target.stat().st_mode & 0o777 if target.exists() else 0o600
        descriptor, temporary = tempfile.mkstemp(prefix=".omni-write-", dir=target.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, mode)
            # Validate again immediately before committing, after approval and staging.
            self._check(arguments, context)
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return ToolOutput({"path": arguments["path"], "sha256": content_hash(data)})


class SearchCode(Tool):
    schema = ToolSchema(
        "search_code",
        "Search literal text in UTF-8 files; skips .git, .venv and agent state.",
        parameters(
            {
                "pattern": {"type": "string", "minLength": 1},
                "path": PATH,
                "max_results": {"type": "integer", "minimum": 1, "maximum": 1000},
            },
            ["pattern"],
        ),
    )

    async def execute(self, arguments: dict, context: ToolContext) -> ToolOutput:
        root = resolve_path(context.workspace, arguments.get("path", "."))
        if not root.exists():
            raise ToolError("not_found", "Search path does not exist.")
        matches = []
        truncated = False
        limit = arguments.get("max_results", 100)
        pattern = arguments["pattern"]

        def candidates():
            if root.is_file():
                yield root
                return
            if not root.is_dir():
                raise ToolError("not_regular", "Search requires a file or directory.")
            for directory, folders, files in os.walk(root, followlinks=False):
                folders[:] = sorted(
                    name
                    for name in folders
                    if name not in SKIP_DIRECTORIES and not (Path(directory) / name).is_symlink()
                )
                for name in sorted(files):
                    yield Path(directory) / name

        for candidate in candidates():
            await asyncio.sleep(0)
            try:
                relative = candidate.relative_to(context.workspace)
                if any(part in SKIP_DIRECTORIES for part in relative.parts):
                    continue
                path = resolve_path(context.workspace, str(relative))
                text = decode_text(read_bytes(path, context.max_file_bytes))
            except (ToolError, OSError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if pattern in line:
                    if len(matches) == limit:
                        return ToolOutput({"matches": matches}, truncated=True)
                    matches.append({"path": str(relative), "line": number, "text": line[:2000]})
                    truncated |= len(line) > 2000
        return ToolOutput({"matches": matches}, truncated=truncated)
