import asyncio
import os
import signal
import subprocess
import sys

import pytest

from omniassistant.contracts.runs import RunConfig
from omniassistant.entrypoints.cli import TerminalApproval
from omniassistant.permissions.protocol import ApprovalRequest


def test_help_and_version_without_credentials():
    for option in ("--help", "--version"):
        result = subprocess.run(
            [sys.executable, "-m", "omniassistant", option],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0
        assert result.stdout


def test_missing_key_is_a_configuration_error(tmp_path):
    env = os.environ.copy()
    env.pop("OMNIASSISTANT_API_KEY", None)
    env.pop("DEEPSEEK_API_KEY", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "omniassistant",
            "Read a file",
            "--workspace",
            str(tmp_path),
            "--env-file",
            str(tmp_path / "missing.env"),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert "API_KEY" in result.stderr


@pytest.mark.parametrize(
    "mode,exit_code,status",
    [
        ("completed", 0, "completed"),
        ("failed", 1, "failed"),
        ("limited", 2, "limited"),
        ("denied", 0, "completed"),
    ],
)
def test_cli_exit_codes_and_noninteractive_write_denial(tmp_path, mode, exit_code, status):
    program = """
import json,sys
import omniassistant.entrypoints.cli as cli
from omniassistant.errors import ModelError
from omniassistant.contracts.messages import Message, ModelCapabilities, ModelResponse, ToolCall
mode=sys.argv.pop(1)
class Provider:
    def capabilities(self, model):
        return ModelCapabilities(True,1000000)
    async def complete(self, request):
        if mode == "failed":
            raise ModelError("test_error","Expected model failure")
        if mode == "denied":
            if request.messages[-1].role != "tool":
                call=ToolCall("write","write_file",json.dumps({"path":"blocked","content":"x"}))
                return ModelResponse(Message("assistant",tool_calls=(call,)),"tool_calls")
            assert json.loads(request.messages[-1].content)["status"] == "denied"
        return ModelResponse(Message("assistant","Done"),"length" if mode=="limited" else "stop")
    async def aclose(self):
        pass
cli.DeepSeekProvider=lambda *args,**kwargs: Provider()
raise SystemExit(cli.main(sys.argv[1:]))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            program,
            mode,
            "A task",
            "--workspace",
            str(tmp_path),
            "--env-file",
            str(tmp_path / "missing"),
            "--json",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == exit_code, result.stderr
    import json

    assert json.loads(result.stdout)["status"] == status
    assert not (tmp_path / "blocked").exists()


def test_noninteractive_approval_is_denied(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    request = ApprovalRequest("1", "write_file", {}, "/workspace", "write preview")
    assert asyncio.run(TerminalApproval().approve(request)) is False


def test_sigint_returns_cancelled_json_and_exit_code(tmp_path):
    program = """
import asyncio, sys
import omniassistant.entrypoints.cli as cli
from omniassistant.contracts.messages import ModelCapabilities
class SlowProvider:
    def capabilities(self, model):
        return ModelCapabilities(True, 1000000)
    async def complete(self, request):
        print("READY", file=sys.stderr, flush=True)
        await asyncio.sleep(30)
    async def aclose(self):
        pass
cli.DeepSeekProvider = lambda *args, **kwargs: SlowProvider()
raise SystemExit(cli.main(sys.argv[1:]))
"""
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            program,
            "A task",
            "--workspace",
            str(tmp_path),
            "--env-file",
            str(tmp_path / "missing"),
            "--json",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Read readiness with a deadline, so a regression cannot hang the test suite.
        import selectors

        selector = selectors.DefaultSelector()
        selector.register(process.stderr, selectors.EVENT_READ)
        assert selector.select(timeout=5)
        assert "step 1" in process.stderr.readline()
        assert "READY" in process.stderr.readline()
        selector.close()
        process.send_signal(signal.SIGINT)
        stdout, stderr = process.communicate(timeout=5)
        import json

        assert json.loads(stdout)["status"] == "cancelled", stderr
        assert process.returncode == 130
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


@pytest.mark.parametrize(
    "options",
    [
        {"max_steps": 0},
        {"tool_timeout_s": -1},
        {"model_timeout_s": float("nan")},
        {"model_timeout_s": float("inf")},
        {"max_output_tokens": 0},
        {"max_steps": 1.5},
        {"max_result_bytes": 20},
    ],
)
def test_invalid_configuration_is_rejected(options):
    with pytest.raises(ValueError):
        RunConfig(**options)
