"""Evaluation files stay in a disposable checkout; commands run in isolated Docker."""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

from omniassistant.contracts.workspace import CommandOutput
from omniassistant.errors import ExecutionError
from omniassistant.services.workspace.local import LocalWorkspace
from omniassistant.services.workspace.process import ProcessRunner


class EvaluationWorkspace:
    label = "evaluation"

    def __init__(self, root: Path, image: str = "python:3.12"):
        self.local = LocalWorkspace(root)
        self.image = image
        self.input_identity = f"evaluation:{self.local.root}:{image}"
        self._containers: set[str] = set()
        self._control = ProcessRunner()
        self._broken = False
        self._closed = False

    def _check(self):
        if self._closed or self._broken:
            raise ExecutionError(
                "evaluation_unavailable", "This evaluation workspace cannot continue."
            )

    def normalize_path(self, path: str, *, allow_root: bool = False) -> str:
        self._check()
        return self.local.normalize_path(path, allow_root=allow_root)

    async def prepare_command(self, cwd: str) -> str:
        self._check()
        return await self.local.prepare_command(cwd)

    async def read(self, path: str, limit: int) -> bytes:
        self._check()
        return await self.local.read(path, limit)

    async def exists(self, path: str) -> bool:
        self._check()
        return await self.local.exists(path)

    async def files(self, path: str) -> tuple[list[str], bool]:
        self._check()
        return await self.local.files(path)

    async def read_for_write(self, path: str, limit: int) -> bytes | None:
        self._check()
        return await self.local.read_for_write(path, limit)

    async def write(
        self, path: str, content: bytes, *, expected_hash: str | None, limit: int
    ) -> None:
        self._check()
        await self.local.write(path, content, expected_hash=expected_hash, limit=limit)

    async def _remove(self, name: str):
        try:
            output = await self._control.run(
                ["docker", "rm", "-f", name], self.local.root, 30, 1024
            )
            if output.exit_code:
                # --rm may already have removed it; verify absence rather than ignoring errors.
                remaining = await self._control.run(
                    ["docker", "ps", "-aq", "--filter", f"name=^/{name}$"],
                    self.local.root,
                    30,
                    1024,
                )
                if remaining.exit_code or remaining.stdout.strip() or remaining.truncated:
                    raise ExecutionError(
                        "evaluation_cleanup", "Could not confirm container deletion."
                    )
        except (OSError, TimeoutError) as error:
            self._broken = True
            raise ExecutionError(
                "evaluation_cleanup", "Could not confirm container deletion."
            ) from error
        except ExecutionError:
            self._broken = True
            raise
        self._containers.discard(name)

    async def _cleanup(self, name: str):
        cleanup = asyncio.create_task(self._remove(name))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    async def command(
        self, argv: list[str], cwd: str, timeout_s: float, output_limit: int
    ) -> CommandOutput:
        relative = await self.prepare_command(cwd)
        name = f"omni-eval-{uuid4().hex}"
        command = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--network",
            "none",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "256",
            "--mount",
            f"type=bind,src={self.local.root},dst=/workspace",
            "--workdir",
            str(Path("/workspace") / relative),
            self.image,
            *argv,
        ]
        self._containers.add(name)
        try:
            return await self.local.runner.run(command, self.local.root, timeout_s, output_limit)
        finally:
            await self._cleanup(name)

    async def export(self, destination: Path) -> Path | None:
        self._check()
        return None  # The evaluator collects Git diff from the checkout after the Run.

    async def close(self) -> None:
        if self._closed:
            return
        try:
            await self.local.close()
            for name in tuple(self._containers):
                await self._cleanup(name)
        finally:
            await self._control.close()
            self._closed = True
