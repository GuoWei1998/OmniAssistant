"""Real CLI acceptance in a PTY, with narrowly checked one-shot approvals."""

import ast
import errno
import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.getenv("OMNIASSISTANT_LIVE_TEST") != "1" or os.name != "posix",
        reason="Live POSIX CLI acceptance is opt-in",
    ),
]


def safe_fixture_change(arguments: dict) -> bool:
    """Only approve the fixture's simple add function, with no arbitrary statements."""
    if arguments.get("path") != "calculator.py":
        return False
    try:
        tree = ast.parse(arguments["content"])
    except (SyntaxError, KeyError):
        return False
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        return False
    function = tree.body[0]
    if function.name != "add" or function.decorator_list or function.args.defaults:
        return False
    if (
        function.returns is not None
        or function.type_params
        or function.args.posonlyargs
        or function.args.kwonlyargs
        or function.args.vararg
        or function.args.kwarg
        or any(argument.annotation is not None for argument in function.args.args)
    ):
        return False
    if [argument.arg for argument in function.args.args] != ["a", "b"]:
        return False
    expected = ast.parse("return a + b").body[0]
    return len(function.body) == 1 and ast.dump(function.body[0]) == ast.dump(expected)


def read_events(workspace: Path) -> list[dict]:
    events = []
    for path in (workspace / ".omniassistant/runs").glob("*/events.jsonl"):
        for line in path.read_text().splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                # The last line may be in flight while the subprocess is writing.
                continue
    return events


def test_real_cli_repairs_failing_repository_with_approvals(tmp_path):
    import pty

    (tmp_path / "calculator.py").write_text("def add(a, b):\n    return a - b\n")
    (tmp_path / "test_calculator.py").write_text(
        "import unittest\nfrom calculator import add\n\n"
        "class AdditionTests(unittest.TestCase):\n"
        "    def test_positive(self):\n        self.assertEqual(add(2, 3), 5)\n"
        "    def test_negative(self):\n        self.assertEqual(add(-2, 3), 1)\n"
    )
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    test_argv = [sys.executable, "-m", "unittest", "-v"]
    before = subprocess.run(test_argv, cwd=tmp_path, capture_output=True, timeout=10)
    assert before.returncode == 1
    task = (
        "Fix the failing tests in this repository and verify the fix. First run the tests, "
        "use search_code and read_file to locate and understand the bug, then change only "
        "calculator.py with write_file and expected_hash. Keep calculator.py as exactly one "
        "function add(a, b) whose only statement returns the correct arithmetic expression. "
        "Do not change tests. Run tests again and report evidence. For execute_command use "
        f"exactly this argv: {json.dumps(test_argv)}."
    )
    master, slave = pty.openpty()
    process = None
    transcript = bytearray()
    decisions = []
    answered = set()
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "omniassistant",
                "--workspace",
                str(tmp_path),
                "--env-file",
                str(Path.cwd() / ".env"),
                "--max-steps",
                "12",
                task,
            ],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env={**os.environ, "OMNIASSISTANT_THINKING": "false"},
            start_new_session=True,
        )
        os.close(slave)
        slave = None
        deadline = time.monotonic() + 180
        while process.poll() is None:
            assert time.monotonic() < deadline, "Live CLI acceptance timed out"
            readable, _, _ = select.select([master], [], [], 0.1)
            if not readable:
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError as error:
                if error.errno == errno.EIO:
                    break
                raise
            transcript.extend(chunk)
            if b"Allow this operation once? [y/N] " not in transcript:
                continue
            requests = [
                event for event in read_events(tmp_path) if event["type"] == "approval.requested"
            ]
            for event in requests:
                request = event["data"]
                identity = (event["run_id"], request["call_id"])
                if identity in answered:
                    continue
                arguments = request["arguments"]
                allowed = (
                    request["tool_name"] == "write_file" and safe_fixture_change(arguments)
                ) or (
                    request["tool_name"] == "execute_command"
                    and arguments.get("argv") == test_argv
                    and arguments.get("cwd", ".") == "."
                )
                os.write(master, b"y\n" if allowed else b"n\n")
                answered.add(identity)
                decisions.append((request["tool_name"], allowed))
        assert process.wait(timeout=5) == 0, transcript.decode(errors="replace")[-5000:]
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        os.close(master)
        if slave is not None:
            os.close(slave)
    after = subprocess.run(test_argv, cwd=tmp_path, capture_output=True, timeout=10)
    assert after.returncode == 0, after.stderr.decode()
    assert ("write_file", True) in decisions
    assert decisions.count(("execute_command", True)) >= 2
    events = read_events(tmp_path)
    assert events[-1]["type"] == "run.finished"
    assert events[-1]["data"]["status"] == "completed"
    assert {event["data"]["name"] for event in events if event["type"] == "tool.called"} >= {
        "read_file",
        "write_file",
        "search_code",
        "execute_command",
    }
    commands = [
        event["data"]["content"]["exit_code"]
        for event in events
        if event["type"] == "tool.finished" and "exit_code" in event["data"]["content"]
    ]
    assert commands[0] == 1 and commands[-1] == 0
    calls = {event["data"]["call_id"] for event in events if event["type"] == "tool.called"}
    results = [event["data"]["call_id"] for event in events if event["type"] == "tool.finished"]
    assert set(results) == calls and len(results) == len(calls)
