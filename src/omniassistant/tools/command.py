"""Approved subprocesses with bounded output and process-group cleanup."""

import asyncio
import os
import signal

from omniassistant.errors import ToolError
from omniassistant.models import ToolContext, ToolOutput, ToolSchema
from omniassistant.tools.base import PreparedOperation, Tool, parameters
from omniassistant.tools.workspace import resolve_path

ENVIRONMENT_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT")


async def stop_process_group(process: asyncio.subprocess.Process):
    """Stop descendants too, including after the direct child has already exited."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        if sig == signal.SIGTERM:
            await asyncio.sleep(0.2)
    await process.wait()


class ExecuteCommand(Tool):
    requires_approval = True
    schema = ToolSchema(
        "execute_command",
        "Run an argv list without an implicit shell, after approval. "
        "No interactive input or persistent background jobs. cwd is workspace-relative.",
        parameters(
            {
                "argv": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string"},
                },
                "cwd": {"type": "string"},
            },
            ["argv"],
        ),
    )

    def prepare(self, arguments: dict, context: ToolContext) -> PreparedOperation:
        if os.name != "posix":
            raise ToolError("unsupported_platform", "Command execution requires POSIX.")
        cwd = resolve_path(context.workspace, arguments.get("cwd", "."))
        if not cwd.is_dir():
            raise ToolError("invalid_cwd", "Command cwd must be an existing directory.")
        if any("\0" in item for item in arguments["argv"]):
            raise ToolError("invalid_arguments", "argv must not contain NUL bytes.")
        if not arguments["argv"][0]:
            raise ToolError("invalid_arguments", "The executable must not be empty.")
        return PreparedOperation(f"cwd: {cwd}\nargv: {arguments['argv']!r}", (str(cwd),))

    async def execute(self, arguments: dict, context: ToolContext) -> ToolOutput:
        cwd = resolve_path(context.workspace, arguments.get("cwd", "."))
        environment = {key: os.environ[key] for key in ENVIRONMENT_KEYS if key in os.environ}
        creation = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *arguments["argv"],
                cwd=cwd,
                env=environment,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        )
        try:
            process = await asyncio.shield(creation)
        except asyncio.CancelledError:
            # A cancellation during spawn must not lose ownership of the new process.
            try:
                process = await creation
            except OSError:
                raise asyncio.CancelledError from None

            async def discard(stream):
                while await stream.read(8192):
                    pass

            drain = asyncio.gather(discard(process.stdout), discard(process.stderr))
            try:
                await stop_process_group(process)
            finally:
                await drain
            raise
        per_stream_limit = max(1, context.max_result_bytes // 4)

        async def collect(stream):
            retained = bytearray()
            truncated = False
            while chunk := await stream.read(8192):
                remaining = per_stream_limit - len(retained)
                retained.extend(chunk[:remaining])
                truncated |= len(chunk) > remaining
            return retained.decode("utf-8", errors="replace"), truncated

        readers = [
            asyncio.create_task(collect(process.stdout)),
            asyncio.create_task(collect(process.stderr)),
        ]
        try:
            stdout, stderr = await asyncio.gather(*readers)
            await process.wait()
        finally:
            # This also runs on timeout/cancellation; never abandon owned work.
            cleanup = asyncio.create_task(stop_process_group(process))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
            finally:
                for reader in readers:
                    reader.cancel()
                await asyncio.gather(*readers, return_exceptions=True)
        return ToolOutput(
            {"exit_code": process.returncode, "stdout": stdout[0], "stderr": stderr[0]},
            truncated=stdout[1] or stderr[1],
        )
