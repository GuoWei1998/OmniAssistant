"""Run-scoped execution contract. Implementations own the workspace and its lifetime."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class CommandOutput:
    exit_code: int
    stdout: bytes
    stderr: bytes
    truncated: bool = False


class ExecutionWorkspace(Protocol):
    label: str

    async def read(self, path: str, limit: int) -> bytes: ...
    async def exists(self, path: str) -> bool: ...
    async def write(self, path: str, content: bytes) -> None: ...
    async def files(self, path: str) -> tuple[list[str], bool]: ...
    async def command(
        self, argv: list[str], cwd: str, timeout_s: float, output_limit: int
    ) -> CommandOutput: ...
    async def export(self, destination: Path) -> Path | None: ...
    async def close(self) -> None: ...
