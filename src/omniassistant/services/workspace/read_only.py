"""Run-scoped read-only view; input preparation and cleanup remain host responsibilities."""

from pathlib import Path
from typing import NoReturn

from omniassistant.contracts.workspace import CommandOutput, ExecutionWorkspace
from omniassistant.errors import ToolError


class ReadOnlyWorkspace:
    def __init__(self, workspace: ExecutionWorkspace):
        self._workspace = workspace

    @property
    def label(self) -> str:
        return self._workspace.label

    @property
    def input_identity(self) -> str:
        return self._workspace.input_identity

    def normalize_path(self, path: str, *, allow_root: bool = False) -> str:
        return self._workspace.normalize_path(path, allow_root=allow_root)

    async def read(self, path: str, limit: int) -> bytes:
        return await self._workspace.read(path, limit)

    async def exists(self, path: str) -> bool:
        return await self._workspace.exists(path)

    async def files(self, path: str) -> tuple[list[str], bool]:
        return await self._workspace.files(path)

    @staticmethod
    def _deny() -> NoReturn:
        raise ToolError("plan_read_only", "Plan mode does not permit writes or commands.")

    async def prepare_command(self, cwd: str) -> str:
        self._deny()

    async def read_for_write(self, path: str, limit: int) -> bytes | None:
        self._deny()

    async def write(
        self, path: str, content: bytes, *, expected_hash: str | None, limit: int
    ) -> None:
        self._deny()

    async def command(
        self, argv: list[str], cwd: str, timeout_s: float, output_limit: int
    ) -> CommandOutput:
        self._deny()

    async def export(self, destination: Path) -> Path | None:
        return None

    async def close(self) -> None:
        await self._workspace.close()
