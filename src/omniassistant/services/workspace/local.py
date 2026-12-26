"""Run-scoped access to a trusted local directory; this is not sandbox isolation."""

import asyncio
import hashlib
import os
import stat
import tempfile
from pathlib import Path

from omniassistant.contracts.workspace import CommandOutput
from omniassistant.errors import ExecutionError, ToolError
from omniassistant.services.workspace.paths import SKIP_DIRECTORIES, read_bytes, resolve_path
from omniassistant.services.workspace.process import ProcessRunner

LIST_LIMIT = 4096


class LocalWorkspace:
    label = "local"

    def __init__(self, root: Path):
        self.root = root.resolve(strict=True)
        self.input_identity = f"local:{self.root}"
        if not self.root.is_dir():
            raise ValueError("Workspace must be a directory.")
        self.runner = ProcessRunner()
        self.closed = False

    def _target(self, path: str) -> Path:
        if self.closed:
            raise ExecutionError("workspace_closed", "This workspace is closed.")
        return resolve_path(self.root, path)

    def normalize_path(self, path: str, *, allow_root: bool = False) -> str:
        return self._target(path).relative_to(self.root).as_posix()

    async def prepare_command(self, cwd: str) -> str:
        if os.name != "posix":
            raise ToolError("unsupported_platform", "Command execution requires POSIX.")
        target = self._target(cwd)
        if not target.is_dir():
            raise ToolError("invalid_cwd", "Command cwd must be an existing directory.")
        return target.relative_to(self.root).as_posix()

    async def read(self, path: str, limit: int) -> bytes:
        try:
            return read_bytes(self._target(path), limit)
        except IsADirectoryError as error:
            raise ToolError(
                "not_regular",
                "Path is a directory. Use search_code with this path "
                "or read a specific file within it.",
            ) from error
        except FileNotFoundError as error:
            raise ToolError("file_unavailable", "Workspace file is missing.") from error

    async def exists(self, path: str) -> bool:
        try:
            self._target(path).stat()
        except FileNotFoundError:
            return False
        return True

    async def read_for_write(self, path: str, limit: int) -> bytes | None:
        target = self._target(path)
        if not target.parent.is_dir():
            raise ToolError(
                "missing_parent", "Create parent directories through an approved command."
            )
        try:
            return read_bytes(target, limit)
        except FileNotFoundError:
            return None

    async def write(
        self, path: str, content: bytes, *, expected_hash: str | None, limit: int
    ) -> None:
        if len(content) > limit:
            raise ToolError("file_too_large", "New content exceeds the file size limit.")
        target = self._target(path)

        async def check():
            # Resolve again to detect paths changed while staging the replacement.
            current = self._target(path)
            if current != target:
                raise ToolError("file_conflict", "File target changed while writing.")
            previous = await self.read_for_write(path, limit)
            actual = hashlib.sha256(previous).hexdigest() if previous is not None else None
            if actual != expected_hash:
                raise ToolError("file_conflict", "Read the current file and use its sha256.")

        await check()
        mode = stat.S_IMODE(target.stat().st_mode) & 0o777 if target.exists() else 0o600
        descriptor, temporary = tempfile.mkstemp(prefix=".omni-write-", dir=target.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, mode)
            await check()
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)

    async def files(self, path: str) -> tuple[list[str], bool]:
        root = self._target(path)
        if not root.exists():
            raise ToolError("not_found", "Search path does not exist.")
        if not root.is_file() and not root.is_dir():
            raise ToolError("not_regular", "Search requires a file or directory.")

        def listing_failed(error):
            raise ToolError(
                "file_unavailable", "Cannot enumerate this workspace directory."
            ) from error

        def candidates():
            if root.is_file():
                yield root
                return
            for directory, folders, files in os.walk(
                root, followlinks=False, onerror=listing_failed
            ):
                folders[:] = sorted(
                    name
                    for name in folders
                    if name not in SKIP_DIRECTORIES and not (Path(directory) / name).is_symlink()
                )
                for name in sorted(files):
                    yield Path(directory) / name

        paths = []
        for candidate in candidates():
            await asyncio.sleep(0)
            relative = candidate.relative_to(self.root)
            if any(part in SKIP_DIRECTORIES for part in relative.parts):
                continue
            try:
                resolve_path(self.root, relative.as_posix())
            except ToolError:
                continue
            if len(paths) == LIST_LIMIT:
                return paths, True
            paths.append(relative.as_posix())
        return paths, False

    async def command(
        self, argv: list[str], cwd: str, timeout_s: float, output_limit: int
    ) -> CommandOutput:
        relative = await self.prepare_command(cwd)
        return await self.runner.run(argv, self._target(relative), timeout_s, output_limit)

    async def export(self, destination: Path) -> Path | None:
        return None  # Local edits are already in the caller-owned directory.

    async def close(self) -> None:
        self.closed = True
        await self.runner.close()
