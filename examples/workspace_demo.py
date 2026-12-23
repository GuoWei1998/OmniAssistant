"""Run the coding tools once locally and once inside an agent-env sandbox.

No model is involved: this demo shows how the same tools dispatch to
different execution backends through ToolContext.execution. The CLI always
asks for approval before write_file and execute_command; this demo calls
tool.execute directly and therefore bypasses approval.

Usage:
    uv run python examples/workspace_demo.py local <workspace-dir>
    uv run python examples/workspace_demo.py sandbox <workspace-dir> \
        --manager http://127.0.0.1:8080 --upload message.txt --export message.txt
"""

import argparse
import asyncio
import tempfile
from pathlib import Path

from omniassistant.contracts.workspace import ExecutionWorkspace
from omniassistant.errors import ToolError
from omniassistant.events import RunEvents
from omniassistant.infrastructure.trace.jsonl import JsonlEventSink
from omniassistant.services.workspace.agent_env import AgentEnvWorkspace
from omniassistant.services.workspace.local import LocalWorkspace
from omniassistant.tools import coding_tools
from omniassistant.tools.protocol import ToolContext


async def demo(workspace: Path, execution: ExecutionWorkspace) -> None:
    registry = coding_tools()
    registry.freeze()
    context = ToolContext(
        workspace, "demo-session", "demo-run", 1, timeout_s=30, execution=execution
    )
    environment = context.environment
    try:
        # 1. Read the input file. In sandbox mode this lazily creates the
        #    sandbox and uploads the files passed via --upload.
        data = (await registry.get("read_file").execute({"path": "message.txt"}, context)).data
        print(f"[{environment}] read_file: {data['text'].strip()!r} sha256={data['sha256'][:12]}…")

        # 2. Replace it through the same write_file tool.
        result = await registry.get("write_file").execute(
            {"path": "message.txt", "content": "after\n", "expected_hash": data["sha256"]},
            context,
        )
        print(f"[{environment}] write_file: sha256={result.data['sha256'][:12]}…")

        # 3. Verify with the same execute_command tool.
        result = await registry.get("execute_command").execute(
            {"argv": ["cat", "message.txt"], "cwd": "."}, context
        )
        print(
            f"[{environment}] execute_command: exit={result.data['exit_code']} "
            f"stdout={result.data['stdout']!r}"
        )

        # 4. In sandbox mode, export the modified file back to a local copy.
        #    export() receives the destination directory, like the runtime does.
        destination = Path(tempfile.mkdtemp(prefix="workspace-demo-export-")) / "exports"
        if await execution.export(destination):
            exported = (destination / "message.txt").read_text().strip()
            print(f"[{environment}] exported: {exported!r}")
    except ToolError as error:
        print(f"[{environment}] tool error: {error}")
        raise SystemExit(1) from None
    finally:
        await execution.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("local", "sandbox"))
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--manager", default="http://127.0.0.1:8080")
    parser.add_argument("--upload", action="append", default=[])
    parser.add_argument("--export", action="append", default=[])
    arguments = parser.parse_args()

    workspace = arguments.workspace.resolve()
    if not workspace.is_dir():
        raise SystemExit(f"Workspace is not a directory: {workspace}")
    seed = workspace / "message.txt"
    seed.write_text("before\n")

    execution: ExecutionWorkspace = LocalWorkspace(workspace)
    if arguments.mode == "sandbox":
        execution = AgentEnvWorkspace(
            arguments.manager,
            workspace,
            RunEvents(
                JsonlEventSink(workspace / ".omniassistant" / "demo" / "events.jsonl"),
                "demo-session",
                "demo-run",
            ),
            uploads=tuple(arguments.upload),
            exports=tuple(arguments.export),
        )
    asyncio.run(demo(workspace, execution))


if __name__ == "__main__":
    main()
