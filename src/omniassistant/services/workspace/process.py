"""Owned subprocesses with bounded output and cancellation-safe process-group cleanup."""

import asyncio
import os
import signal
from pathlib import Path

from omniassistant.contracts.workspace import CommandOutput
from omniassistant.errors import ExecutionError, ToolError

ENVIRONMENT_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT")


async def stop_process_group(process: asyncio.subprocess.Process):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        except OSError as error:
            raise ExecutionError(
                "workspace_cleanup", "Could not confirm process-group termination."
            ) from error
        if sig == signal.SIGTERM:
            await asyncio.sleep(0.2)
    await process.wait()


class ProcessRunner:
    def __init__(self):
        self._active: set[asyncio.Task] = set()
        self._closed = False

    async def run(
        self, argv: list[str], cwd: Path, timeout_s: float, output_limit: int
    ) -> CommandOutput:
        if self._closed:
            raise ExecutionError("workspace_closed", "This process runner is closed.")
        if os.name != "posix":
            raise ToolError("unsupported_platform", "Command execution requires POSIX.")
        task = asyncio.current_task()
        self._active.add(task)
        try:
            async with asyncio.timeout(timeout_s):
                return await self._execute(argv, cwd, max(1, output_limit))
        finally:
            self._active.discard(task)

    async def _execute(self, argv, cwd, output_limit):
        environment = {key: os.environ[key] for key in ENVIRONMENT_KEYS if key in os.environ}
        creation = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *argv,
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
            # Spawn may have succeeded even though the caller was cancelled.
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

        async def collect(stream):
            retained = bytearray()
            truncated = False
            while chunk := await stream.read(8192):
                remaining = max(0, output_limit - len(retained))
                retained.extend(chunk[:remaining])
                truncated |= len(chunk) > remaining
            return bytes(retained), truncated

        readers = [
            asyncio.create_task(collect(process.stdout)),
            asyncio.create_task(collect(process.stderr)),
        ]
        try:
            stdout, stderr = await asyncio.gather(*readers)
            await process.wait()
        finally:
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
        return CommandOutput(process.returncode, stdout[0], stderr[0], stdout[1] or stderr[1])

    async def close(self):
        self._closed = True
        tasks = tuple(task for task in self._active if task is not asyncio.current_task())
        for task in tasks:
            task.cancel()
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, ExecutionError):
                    raise result
