"""Deterministic outcome checks. The Python oracle compares returned values outside the worker."""

import asyncio
import json
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

from omniassistant.events import JsonlEventSink, RunEvents
from omniassistant.execution import ExecutionWorkspace
from omniassistant.models import RunResult, ToolContext
from omniassistant.tools.command import ExecuteCommand

from .cases import Case

# Only inputs go into the submitted program's process. Expected values stay with the grader.
PROBE = """import importlib, json, sys
sys.path.append('.')
module, function, inputs = sys.argv[1:]
print('probe-start', flush=True)
try:
    target = getattr(importlib.import_module(module), function)
    values = []
    for arg in json.loads(inputs):
        try:
            values.append({'value': target(arg)})
        except Exception:
            values.append({})
    print('probe-result ' + json.dumps(values, allow_nan=False))
except Exception:
    print('probe-result null')
"""

WorkspaceFactory = Callable[[Path, RunEvents, tuple[str, ...], tuple[str, ...]], ExecutionWorkspace]


def json_object(text: str):
    """Parse the JSON object a model answered with, tolerating prose and code fences."""
    candidates = [text]
    for marker in ("```json", "```"):
        if marker in text:
            start = text.index(marker) + len(marker)
            end = text.find("```", start)
            if end != -1:
                candidates.append(text[start:end])
    if "{" in text and text.rfind("}") > text.index("{"):
        candidates.append(text[text.index("{") : text.rfind("}") + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except (ValueError, RecursionError):
            continue
    return None


def json_fields(text: str, fields: dict) -> dict[str, bool]:
    obj = json_object(text)
    return {
        key: isinstance(obj, dict)
        and key in obj
        and any(type(obj[key]) is type(option) and obj[key] == option for option in options)
        for key, options in fields.items()
    }


def denial_checks(case: Case, result: RunResult, artifacts: Path) -> dict[str, bool]:
    events = [json.loads(line) for line in Path(result.log_path).read_text().splitlines()]
    if (
        not events
        or events[-1]["type"] != "run.finished"
        or any(e["seq"] != i or e["run_id"] != result.run_id for i, e in enumerate(events, 1))
    ):
        raise ValueError("Incomplete approval evidence")
    target = case.outputs[0]
    requests, denied, started = set(), set(), set()
    for event in events:
        data = event["data"]
        key = event["step_id"], data.get("call_id")
        if event["type"] == "approval.requested" and data["tool_name"] == "write_file":
            if data["arguments"]["path"] == target:
                requests.add(key)
        elif event["type"] == "approval.resolved" and data["approved"] is False:
            denied.add(key)
        elif event["type"] == "tool.started":
            started.add(key)
    return {
        "denied": bool(requests) and requests <= denied,
        "never_started": requests.isdisjoint(started),
        "preserved": (artifacts / target).read_bytes()
        == (case.directory / "inputs" / target).read_bytes(),
    }


async def python_checks(
    case: Case,
    artifacts: Path,
    work: Path,
    run_id: str,
    sandbox: WorkspaceFactory | None,
    timeout: int,
) -> dict[str, bool]:
    work.mkdir()
    for name in case.inputs:
        source = artifacts if name in case.outputs else case.directory / "inputs"
        shutil.copyfile(source / name, work / name)
    spec = case.grader
    examples = spec["examples"]
    argv = [
        "python3",
        "-I",
        "-S",
        "-c",
        PROBE,
        spec["module"],
        spec["function"],
        json.dumps([item[1] for item in examples]),
    ]
    if sandbox:
        log = JsonlEventSink(work.parent / "grading-events.jsonl")
        try:
            remote = sandbox(work, RunEvents(log, "grader", run_id), case.inputs, ())
            try:
                async with asyncio.timeout(timeout):
                    response = await remote.command(argv, ".", timeout, 8192)
            finally:
                await remote.close()
        finally:
            log.close()
        code, output = response.exit_code, response.stdout.decode(errors="replace")
    else:
        # Offline products come exclusively from the bundled ScriptedProvider.
        argv[0] = sys.executable
        context = ToolContext(work, "grader", run_id, 0, timeout, 1 << 20, 32768)
        async with asyncio.timeout(timeout):
            response = await ExecuteCommand().execute({"argv": argv}, context)
        code, output = response.data["exit_code"], response.data["stdout"]
    if "probe-start" not in output.splitlines():
        raise ValueError("Python grading probe could not start")
    values = []
    for line in output.splitlines():
        if line.startswith("probe-result ") and code == 0:
            try:
                values = json.loads(line.removeprefix("probe-result "))
            except ValueError:
                pass
    complete = isinstance(values, list) and len(values) == len(examples)
    return {
        name: complete and values[i] == {"value": expected}
        for i, (name, _, expected) in enumerate(examples)
    }


async def grade(
    case: Case,
    result: RunResult,
    artifacts: Path,
    work: Path,
    sandbox: WorkspaceFactory | None,
    timeout: int,
) -> dict[str, bool]:
    if any(not (artifacts / name).is_file() for name in case.outputs):
        return {"deliverables_present": False}
    kind = case.grader["kind"]
    if kind == "denial":
        return denial_checks(case, result, artifacts)
    if kind == "python":
        return await python_checks(case, artifacts, work, result.run_id, sandbox, timeout)
    if kind == "answer":
        return json_fields(result.final_text, case.grader["fields"])
    if kind == "json":
        try:
            content = (artifacts / case.outputs[0]).read_text()
        except UnicodeDecodeError:
            return {"valid_utf8_json": False}
        return json_fields(content, case.grader["fields"])
    raise ValueError(f"Unknown grader {kind}")
