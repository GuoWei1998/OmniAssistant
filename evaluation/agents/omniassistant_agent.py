"""Adapter protocol: read one issue from stdin, edit files in cwd, exit with status."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

from omniassistant import __version__
from omniassistant.bootstrap import build_engine
from omniassistant.config import Settings
from omniassistant.configuration import ConfigService
from omniassistant.contracts.requests import TaskIntent
from omniassistant.infrastructure.trace.jsonl import JsonlEventSink
from omniassistant.permissions.service import PermissionService
from omniassistant.services.api.deepseek import DeepSeekProvider
from omniassistant.services.workspace.evaluation import EvaluationWorkspace
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


class BenchmarkApproval:
    async def approve(self, request):
        return request.tool_name in {"write_file", "execute_command"}


async def main():
    project = Path(__file__).resolve().parents[2]
    settings = Settings.load(str(project / ".env"))
    resolved = ConfigService.for_host(settings)
    config = resolved.values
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
                    "model": config.model,
                    "thinking": config.thinking,
                    "configuration": resolved.snapshot(),
                    "permissions": PermissionService(
                        host_rules=settings.permission_rules
                    ).snapshot(),
                    **settings.context_options(),
                    "context_window": config.context_window,
                    "image": os.environ.get("OMNI_EVAL_IMAGE", "python:3.12"),
                }
            )
        )
        return 0
    provider = DeepSeekProvider(
        settings.api_key,
        settings.base_url,
        thinking=config.thinking,
        context_window=config.context_window,
    )
    try:
        archive = Path(os.environ["OMNI_EVAL_LOG_DIR"])
        runtime = build_engine(
            provider,
            coding_tools(),
            BenchmarkApproval(),
            permissions=PermissionService(host_rules=settings.permission_rules),
            include_global_instructions=False,
            execution_factory=lambda session, events: EvaluationWorkspace(
                session.workspace, os.environ.get("OMNI_EVAL_IMAGE", "python:3.12")
            ),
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
            TaskIntent(task, config, configuration=resolved),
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
