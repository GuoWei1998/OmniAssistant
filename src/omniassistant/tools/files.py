"""Bounded UTF-8 file tools, with optimistic concurrency on writes."""

import difflib

from omniassistant.contracts.messages import ToolSchema
from omniassistant.errors import ToolError
from omniassistant.tools.base import PreparedOperation, Tool, parameters
from omniassistant.tools.protocol import ToolContext, ToolOutput
from omniassistant.tools.workspace import content_hash, decode_text

PATH = {"type": "string", "minLength": 1, "description": "Relative workspace path"}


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
        name = context.execution.normalize_path(arguments["path"])
        data = await context.execution.read(name, context.max_file_bytes)
        lines = decode_text(data).splitlines()
        start = arguments.get("start_line", 1) - 1
        end = start + arguments.get("max_lines", 200)
        selected = lines[start:end]
        return ToolOutput(
            {
                "path": name,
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

    async def _check(self, arguments: dict, context: ToolContext) -> tuple[str, bytes, str, bool]:
        target = context.execution.normalize_path(arguments["path"])
        data = arguments["content"].encode("utf-8")
        if len(data) > context.max_file_bytes:
            raise ToolError("file_too_large", "New content exceeds the file size limit.")
        decode_text(data)
        previous = await context.execution.read_for_write(target, context.max_file_bytes)
        expected = arguments.get("expected_hash")
        actual = content_hash(previous) if previous is not None else None
        if actual != expected:
            raise ToolError("file_conflict", "Read the current file and use its sha256.")
        return (
            target,
            data,
            decode_text(previous) if previous is not None else "",
            previous is not None,
        )

    async def prepare(self, arguments: dict, context: ToolContext) -> PreparedOperation:
        target, _, old, exists = await self._check(arguments, context)
        diff = "".join(
            line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
            for line in difflib.unified_diff(
                old.splitlines(keepends=True),
                arguments["content"].splitlines(keepends=True),
                fromfile=arguments["path"],
                tofile=arguments["path"],
            )
        )
        return PreparedOperation(
            f"Environment: {context.environment}\nTarget: {target!r}\n{diff}",
            (target, exists, old),
        )

    async def execute(self, arguments: dict, context: ToolContext) -> ToolOutput:
        target, data, _, _ = await self._check(arguments, context)
        await context.execution.write(
            target, data, expected_hash=arguments.get("expected_hash"), limit=context.max_file_bytes
        )
        return ToolOutput({"path": target, "sha256": content_hash(data)})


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
        execution = context.execution
        root = execution.normalize_path(arguments.get("path", "."), allow_root=True)
        paths, truncated = await execution.files(root)
        matches = []
        enumeration_incomplete = truncated

        def result(incomplete):
            data = {"matches": matches}
            if enumeration_incomplete:
                data.update(
                    search_scope=root,
                    enumeration_incomplete=True,
                    message="File enumeration was truncated. Search a narrower source directory "
                    "using search_code.path; results do not cover the whole requested scope.",
                )
            return ToolOutput(data, truncated=incomplete)

        for path in paths:
            try:
                data = await getattr(execution, "search_read", execution.read)(
                    path, context.max_file_bytes
                )
                lines = decode_text(data).splitlines()
            except ToolError as error:
                if error.code not in {
                    "file_unavailable",
                    "file_too_large",
                    "binary_file",
                    "encoding",
                    "not_regular",
                    "path_denied",
                }:
                    raise
                continue
            except OSError:
                continue
            for number, line in enumerate(lines, 1):
                if arguments["pattern"] in line:
                    if len(matches) == arguments.get("max_results", 100):
                        return result(True)
                    matches.append({"path": path, "line": number, "text": line[:2000]})
                    truncated |= len(line) > 2000
        return result(truncated)
