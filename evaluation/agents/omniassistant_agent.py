"""Adapter protocol: read one issue from stdin, edit files in cwd, exit with status."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from omniassistant import __version__
from omniassistant.bootstrap import build_engine
from omniassistant.config import Settings
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.infrastructure.trace.jsonl import JsonlEventSink
from omniassistant.services.api.deepseek import DeepSeekProvider
from omniassistant.sessions.transcript import Session
from omniassistant.tools.base import ToolRegistry
from omniassistant.tools.command import ExecuteCommand
from omniassistant.tools.files import ReadFile, SearchCode, WriteFile


class SandboxCommand(ExecuteCommand):
    """Reuse the bounded subprocess collector; only the disposable checkout is mounted."""

    async def execute(self, arguments, context):
        name = f"omni-eval-{uuid4().hex}"
        relative = arguments.get("cwd", ".")
        image = os.environ.get("OMNI_EVAL_IMAGE", "python:3.12")
        argv = [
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
            f"type=bind,src={context.workspace},dst=/workspace",
            "--workdir",
            str(Path("/workspace") / relative),
            image,
            *arguments["argv"],
        ]
        try:
            return await super().execute({"argv": argv}, context)
        finally:
            subprocess.run(
                ["docker", "rm", "-f", name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )


class BenchmarkApproval:
    async def approve(self, request):
        return request.tool_name in {"write_file", "execute_command"}


async def main():
    project = Path(__file__).resolve().parents[2]
    settings = Settings.load(str(project / ".env"))
    if sys.argv[1:] == ["--describe"]:
        if not settings.api_key:
            raise ValueError("Configure OMNIASSISTANT_API_KEY or DEEPSEEK_API_KEY")
        subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        print(
            json.dumps(
                {
                    "version": __version__,
                    "model": settings.model,
                    "thinking": settings.thinking,
                    **settings.context_options(),
                    "context_window": settings.context_window,
                    "image": os.environ.get("OMNI_EVAL_IMAGE", "python:3.12"),
                }
            )
        )
        return 0
    provider = DeepSeekProvider(
        settings.api_key,
        settings.base_url,
        thinking=settings.thinking,
        context_window=settings.context_window,
    )
    registry = ToolRegistry()
    for tool in (ReadFile(), SearchCode(), WriteFile(), SandboxCommand()):
        registry.register(tool)
    try:
        archive = Path(os.environ["OMNI_EVAL_LOG_DIR"])
        runtime = build_engine(
            provider,
            registry,
            BenchmarkApproval(),
            include_global_instructions=False,
            session_directory=archive / "sessions",
            sink_factory=lambda path: JsonlEventSink(archive / path.parent.name / path.name),
        )
        task = (
            "Fix the following repository issue. Edits are collected from this checkout. "
            "Commands run in a disposable, network-isolated Docker container.\n\n"
            + sys.stdin.read()
        )
        result = await runtime.submit(
            Session(Path.cwd()),
            TaskIntent(task, RunConfig(model=settings.model, **settings.context_options())),
        )
        print(f"{result.run_id} {result.status} {result.stop_reason}", flush=True)
        # A budget-limited agent may still have produced a valid partial patch.
        if result.stop_reason in {"http_error", "log_error", "internal_error"}:
            return 2
        return 0 if result.status in {"completed", "limited"} else 1
    finally:
        await provider.aclose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
