"""Agent-env manager and worker wire protocol (reference commit d330a39)."""

import asyncio
import base64
import binascii
import hashlib
import json
import math
import re
import shutil
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import httpx

from omniassistant.contracts.workspace import CommandOutput
from omniassistant.errors import ExecutionError, ToolError
from omniassistant.events import RunEvents
from omniassistant.services.workspace.paths import (
    SKIP_DIRECTORIES,
    read_bytes,
    remote_path,
    resolve_path,
)

FILE_LIMIT = 16 << 20
TRANSFER_LIMIT = 64 << 20
TRANSFER_COUNT = 64
LIST_LIMIT = 256
ID_FORMAT = re.compile(r"[0-9a-f]{32}")
FRAME_LIMIT = 8192


def http_base(value: str) -> str:
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, TypeError):
        raise ValueError("Expected an HTTP(S) base URL.") from None
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
    ):
        raise ValueError("Expected an HTTP(S) base URL without credentials, query or fragment.")
    return str(url).rstrip("/")


def transfer_paths(values: list[str]) -> tuple[str, ...]:
    if len(values) > TRANSFER_COUNT:
        raise ValueError(f"At most {TRANSFER_COUNT} files per transfer.")
    try:
        paths = tuple(dict.fromkeys(remote_path(value) for value in values))
    except ToolError as error:
        raise ValueError(f"Invalid transfer path: {error}") from None
    # File / directory collisions cannot be represented by the worker file API.
    names = set(paths)
    if any(str(parent) in names for path in paths for parent in PurePosixPath(path).parents):
        raise ValueError("Transfer paths cannot contain both a file and one of its descendants.")
    return paths


class _Rejected(ToolError):
    def __init__(self, stage: str, status: int):
        super().__init__("sandbox_http", f"Agent-env {stage} returned HTTP {status}.")
        self.status = status


class AgentEnvWorkspace:
    """A lazy workspace lease. Manager and worker addresses are separate."""

    label = "sandbox"

    def __init__(
        self,
        manager_url: str,
        workspace: Path,
        events: RunEvents,
        uploads: tuple[str, ...] = (),
        exports: tuple[str, ...] = (),
        *,
        input_hashes: dict[str, str] | None = None,
        manager_token: str = "",
        client: httpx.AsyncClient | None = None,
    ):
        self.manager_url = http_base(manager_url)
        self.input_identity = f"sandbox:{self.manager_url}:{workspace.resolve()}"
        self.workspace = workspace
        self.events = events
        self.uploads = uploads
        self.exports = exports
        self.input_hashes = input_hashes or {}
        self.removed_paths: list[str] = []
        self.manager_headers = {"Authorization": f"Bearer {manager_token}"} if manager_token else {}
        self.client = client or httpx.AsyncClient(timeout=10, trust_env=False)
        self.owns_client = client is None
        self.sandbox_id: str | None = None
        self.ready = False
        self.broken = False
        self.closed = False

    @property
    def _sandbox_url(self) -> str:
        return f"{self.manager_url}/v1/sandboxes/{self.sandbox_id}"

    async def _json(self, method: str, url: str, headers: dict, stage: str, **kwargs) -> dict:
        try:
            async with self.client.stream(
                method, url, headers=headers, follow_redirects=False, **kwargs
            ) as response:
                if not response.is_success:
                    raise _Rejected(stage, response.status_code)
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > 16384:
                        raise ValueError("oversized response")
            record = json.loads(content)
            if not isinstance(record, dict):
                raise ValueError("expected object")
            return record
        except httpx.HTTPError:
            raise ToolError("sandbox_connection", f"Agent-env {stage} is unreachable.") from None
        except (ValueError, RecursionError):
            raise ToolError("sandbox_protocol", f"Invalid Agent-env {stage} response.") from None

    async def _create(self) -> dict:
        record = await self._json(
            "POST",
            f"{self.manager_url}/v1/sandboxes",
            self.manager_headers,
            "create",
            json={"template": "linux"},
        )
        sandbox_id = record.get("id")
        if not isinstance(sandbox_id, str) or not ID_FORMAT.fullmatch(sandbox_id):
            raise ToolError("sandbox_protocol", "Agent-env did not return a valid sandbox ID.")
        self.sandbox_id = sandbox_id
        self.events.emit("sandbox.created", {"sandbox_id": sandbox_id})
        return record

    async def _ensure_ready(self) -> None:
        if self.closed or self.broken:
            raise ExecutionError("sandbox_unavailable", "This sandbox cannot continue.")
        if self.ready:
            return
        create = asyncio.create_task(self._create())
        try:
            try:
                record = await asyncio.shield(create)
            except asyncio.CancelledError:
                # A successful create must retain its ID even if the caller cancels.
                try:
                    await create
                except ToolError:
                    pass
                raise
            while record.get("status") == "pending":
                await asyncio.sleep(0.25)
                record = await self._json("GET", self._sandbox_url, self.manager_headers, "status")
            if record.get("status") != "ready":
                raise ToolError(
                    "sandbox_not_ready",
                    "Agent-env worker is not ready. Use a Docker or Kubernetes manager.",
                )
            transferred = 0
            for name in self.uploads:
                source = resolve_path(self.workspace, name)
                remote_path(source.relative_to(self.workspace).as_posix())
                content = read_bytes(source, min(FILE_LIMIT, TRANSFER_LIMIT - transferred))
                transferred += len(content)
                await self._upload(name, content)
            self.ready = True
            self.events.emit(
                "sandbox.ready",
                {
                    "sandbox_id": self.sandbox_id,
                    "uploaded_files": len(self.uploads),
                },
            )
        except (ToolError, OSError) as error:
            self.broken = True
            raise ExecutionError("sandbox_startup", str(error)) from error
        except asyncio.CancelledError:
            self.broken = True
            raise

    async def _route(self) -> tuple[str, dict]:
        route = await self._json(
            "POST", f"{self._sandbox_url}/route", self.manager_headers, "route"
        )
        token, base = route.get("token"), route.get("base_url")
        if not isinstance(base, str) or not isinstance(token, str) or not 0 < len(token) <= 2048:
            raise ToolError("sandbox_protocol", "Invalid Agent-env route.")
        try:
            return http_base(base), {"Authorization": f"Bearer {token}"}
        except ValueError as error:
            raise ToolError("sandbox_protocol", str(error)) from None

    def _file_url(self, name: str) -> str:
        return "/files/" + quote(remote_path(name), safe="/")

    async def read(self, path: str, limit: int) -> bytes:
        tail = self._file_url(path)
        await self._ensure_ready()
        base, headers = await self._route()
        try:
            async with self.client.stream(
                "GET", base + tail, headers=headers, follow_redirects=False
            ) as response:
                if response.status_code == 404:
                    raise ToolError("file_unavailable", "Worker file is missing or unavailable.")
                if not response.is_success:
                    raise _Rejected("download", response.status_code)
                buffer = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(buffer) + len(chunk) > limit:
                        raise ToolError("file_too_large", "Worker file exceeds the download limit.")
                    buffer.extend(chunk)
                return bytes(buffer)
        except httpx.HTTPError:
            raise ToolError(
                "sandbox_connection", "Worker download failed. Check worker network reachability."
            ) from None

    async def _upload(self, path: str, content: bytes) -> None:
        base, headers = await self._route()
        try:
            async with self.client.stream(
                "PUT",
                base + self._file_url(path),
                headers=headers,
                content=content,
                follow_redirects=False,
            ) as response:
                if not response.is_success:
                    if response.status_code >= 500:
                        self.broken = True
                        raise ExecutionError(
                            "sandbox_write_unknown", "Worker upload outcome is unknown."
                        )
                    raise _Rejected("upload", response.status_code)
        except httpx.HTTPError:
            self.broken = True
            raise ExecutionError(
                "sandbox_write_unknown", "Worker upload outcome is unknown."
            ) from None
        except asyncio.CancelledError:
            self.broken = True
            raise

    def normalize_path(self, path: str, *, allow_root: bool = False) -> str:
        return remote_path(path, allow_root=allow_root)

    async def prepare_command(self, cwd: str) -> str:
        # Lexical validation only: rejected commands must not create a sandbox.
        return remote_path(cwd, allow_root=True)

    async def read_for_write(self, path: str, limit: int) -> bytes | None:
        try:
            return await self.read(path, limit)
        except ToolError as error:
            if error.code != "file_unavailable":
                raise
            # A 404 can mean unavailable rather than absent; confirm before creating.
            if await self.exists(path):
                raise ToolError(
                    "file_conflict", "Cannot confirm the current file contents."
                ) from error
            return None

    async def write(
        self, path: str, content: bytes, *, expected_hash: str | None, limit: int
    ) -> None:
        if len(content) > limit:
            raise ToolError("file_too_large", "New content exceeds the file size limit.")
        previous = await self.read_for_write(path, limit)
        actual = hashlib.sha256(previous).hexdigest() if previous is not None else None
        if actual != expected_hash:
            raise ToolError("file_conflict", "Read the current file and use its sha256.")
        await self._upload(path, content)

    async def _cancel(self, job: str) -> None:
        try:
            async with asyncio.timeout(5):
                base, headers = await self._route()
                async with self.client.stream(
                    "DELETE", f"{base}/execs/{job}", headers=headers, follow_redirects=False
                ) as response:
                    if not response.is_success:
                        raise _Rejected("cancel", response.status_code)
        except (ToolError, httpx.HTTPError, TimeoutError):
            self.events.emit("sandbox.cancel_unconfirmed", {"sandbox_id": self.sandbox_id})

    async def command(
        self, argv: list[str], cwd: str, timeout_s: float, output_limit: int
    ) -> CommandOutput:
        cwd = remote_path(cwd, allow_root=True)
        if len(json.dumps({"argv": argv, "cwd": cwd}, ensure_ascii=False).encode()) > 32000:
            raise ToolError("invalid_arguments", "Command exceeds the worker request limit.")
        await self._ensure_ready()
        base, headers = await self._route()
        job = None
        try:
            record = await self._json(
                "POST",
                base + "/execs",
                headers,
                "command",
                json={
                    "argv": argv,
                    "cwd": cwd,
                    # The worker deadline must fire before the local tool timeout:
                    # a local expiry cancels the stream and marks the sandbox broken.
                    "timeout_seconds": min(300, max(1, math.ceil(timeout_s) - 2)),
                },
            )
            job = record.get("id")
            if not isinstance(job, str) or not ID_FORMAT.fullmatch(job):
                job = None
                raise ToolError("sandbox_protocol", "Invalid Agent-env execution ID.")
            return await self._collect(job, output_limit)
        except _Rejected as error:
            if job is None and error.status == 422:
                raise ToolError(
                    "command_start_failed",
                    "Agent-env worker could not start the requested process (HTTP 422). "
                    "Check whether the executable is installed and runnable. "
                    "For HTTP requests, try an available client such as wget or Python urllib. "
                    "No connection to the target was attempted by this command.",
                ) from error
            if job is None and error.status in {400, 401, 404, 429}:
                raise
            await self._abort_command(job)
            raise ExecutionError("sandbox_command_unknown", str(error)) from error
        except (ToolError, httpx.HTTPError) as error:
            await self._abort_command(job)
            raise ExecutionError(
                "sandbox_command_unknown",
                "Worker command outcome is unknown. Check worker reachability and event retention.",
            ) from error
        except asyncio.CancelledError:
            await self._abort_command(job)
            raise

    async def _abort_command(self, job: str | None) -> None:
        self.broken = True
        self.events.emit("sandbox.command_unconfirmed", {"sandbox_id": self.sandbox_id})
        if job:
            await self._cancel(job)

    async def _collect(self, job: str, limit: int) -> CommandOutput:
        base, headers = await self._route()
        stdout, stderr = bytearray(), bytearray()
        truncated = False
        sequence = 0
        timed_out = False
        async with self.client.stream(
            "GET",
            f"{base}/execs/{job}/events",
            headers=headers,
            params={"after": 0},
            follow_redirects=False,
            timeout=httpx.Timeout(10, read=None),
        ) as response:
            if not response.is_success:
                raise _Rejected("events", response.status_code)
            pending = bytearray()
            async for chunk in response.aiter_bytes():
                pending.extend(chunk)
                while (end := pending.find(b"\n")) >= 0:
                    line = bytes(pending[:end])
                    del pending[: end + 1]
                    try:
                        event = json.loads(line) if len(line) <= FRAME_LIMIT else None
                        if not isinstance(event, dict) or event.get("seq") != sequence + 1:
                            raise ValueError("invalid sequence or expired cursor")
                        sequence += 1
                        kind = event["kind"]
                        if kind in {"stdout", "stderr"}:
                            target = stdout if kind == "stdout" else stderr
                            data = base64.b64decode(event["data"], validate=True)
                            remaining = limit - len(target)
                            target.extend(data[:remaining])
                            truncated |= len(data) > remaining
                        elif kind == "context deadline exceeded":
                            timed_out = True
                        elif kind == "exit":
                            code = event.get("exit_code", 0)  # Go omits the zero value.
                            if type(code) is not int:
                                raise ValueError("invalid exit code")
                            if timed_out:
                                raise _RemoteDeadline
                            return CommandOutput(code, bytes(stdout), bytes(stderr), truncated)
                        else:
                            raise ValueError("unknown event type")
                    except (ValueError, TypeError, KeyError, binascii.Error, RecursionError):
                        raise ToolError(
                            "sandbox_protocol", "Invalid or expired worker event stream."
                        ) from None
                if len(pending) > FRAME_LIMIT:
                    raise ToolError("sandbox_protocol", "Worker event frame exceeds limit.")
        raise ToolError("sandbox_protocol", "Worker event stream ended without an exit event.")

    async def files(self, path: str) -> tuple[list[str], bool]:
        root = remote_path(path, allow_root=True)
        target = "." if root == "." else "./" + root
        args = ["find", target, "("]
        for name in sorted(SKIP_DIRECTORIES | {".env", ".env.*"}):
            args.extend(["-name", name, "-o"])
        args[-1] = ")"
        args.extend(["-prune", "-o", "-type", "f", "-print0"])
        result = await self.command(args, ".", 30, 65536)
        if result.exit_code:
            raise ToolError("search_failed", "Worker could not list the requested path.")
        paths = []
        truncated = result.truncated
        for raw in result.stdout.split(b"\0")[:-1]:
            try:
                paths.append(remote_path(raw.decode("utf-8")))
            except (ToolError, UnicodeError):
                truncated = True
        return paths[:LIST_LIMIT], truncated or len(paths) > LIST_LIMIT

    async def exists(self, path: str) -> bool:
        name = remote_path(path)
        parent = PurePosixPath(name).parent.as_posix()
        target = "." if parent == "." else "./" + parent + "/."
        # A failed or partial parent listing cannot authorize a write.
        result = await self.command(["find", target, "-maxdepth", "1", "-print0"], ".", 10, 65536)
        if result.exit_code or result.truncated:
            raise ToolError("file_conflict", "Cannot verify the target is absent in the worker.")
        # find may retain the '/.' component used to require a directory.
        entries = result.stdout.decode("utf-8", errors="surrogateescape").split("\0")
        return any(PurePosixPath(entry).as_posix() == name for entry in entries if entry)

    async def export(self, destination: Path) -> Path | None:
        if self.broken:
            raise ExecutionError(
                "sandbox_unavailable", "This sandbox cannot safely export results."
            )
        if not self.exports and not (self.ready and self.input_hashes):
            return None
        if not self.ready:
            raise ExecutionError(
                "missing_deliverable", "The run did not create a remote workspace."
            )
        temporary = Path(tempfile.mkdtemp(prefix=".exports-", dir=destination.parent))
        try:
            transferred = 0
            async with asyncio.timeout(60):
                exported = []
                for name in dict.fromkeys((*self.exports, *self.input_hashes)):
                    try:
                        data = await self.read(name, min(FILE_LIMIT, TRANSFER_LIMIT - transferred))
                    except ToolError as error:
                        if error.code == "file_unavailable" and not await self.exists(name):
                            if name not in self.exports:
                                self.removed_paths.append(name)
                                continue
                            raise ExecutionError(
                                "missing_deliverable", f"Export file is missing: {name}"
                            ) from error
                        raise
                    transferred += len(data)
                    if (
                        name not in self.exports
                        and hashlib.sha256(data).hexdigest() == self.input_hashes[name]
                    ):
                        continue
                    exported.append(name)
                    output = temporary / name
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(data)
            if not exported:
                return None
            temporary.rename(destination)
            self.events.emit("sandbox.exported", {"files": exported})
            return destination
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)

    async def close(self) -> None:
        if self.closed:
            return
        try:
            if self.sandbox_id:
                try:
                    async with self.client.stream(
                        "DELETE",
                        self._sandbox_url,
                        headers=self.manager_headers,
                        follow_redirects=False,
                    ) as response:
                        if not response.is_success and response.status_code != 404:
                            raise _Rejected("close", response.status_code)
                except (ToolError, httpx.HTTPError):
                    self.events.emit("sandbox.close_failed", {"sandbox_id": self.sandbox_id})
                    raise ExecutionError(
                        "sandbox_cleanup",
                        f"Could not confirm deletion of sandbox {self.sandbox_id}.",
                    ) from None
                self.events.emit("sandbox.closed", {"sandbox_id": self.sandbox_id})
        finally:
            self.closed = True
            if self.owns_client:
                await self.client.aclose()


class _RemoteDeadline(TimeoutError):
    """The worker confirmed a command deadline and emitted its exit event."""
