import asyncio
import os
import sys

import pytest
from helpers import Approval, MemorySink, call

from omniassistant.events import RunEvents
from omniassistant.services.workspace.local import LocalWorkspace
from omniassistant.tools import coding_tools
from omniassistant.tools.executor import ToolExecutor
from omniassistant.tools.protocol import ToolContext
from omniassistant.tools.scheduler import ToolScheduler
from omniassistant.tools.workspace import content_hash


def execute(tmp_path, *calls, approval=None, timeout=2, max_result_bytes=20480):
    sink = MemorySink()
    executor = ToolScheduler(
        ToolExecutor(coding_tools(), approval or Approval(), RunEvents(sink, "s", "r"))
    )
    context = ToolContext(
        tmp_path,
        "s",
        "r",
        1,
        timeout,
        max_result_bytes=max_result_bytes,
        execution=LocalWorkspace(tmp_path),
    )
    return asyncio.run(executor.execute_batch(calls, context)), sink.events


@pytest.mark.parametrize("path", ["../escape.txt", "/etc/passwd", "a/../../escape.txt"])
def test_rejects_outside_paths(tmp_path, path):
    results, _ = execute(tmp_path, call("read_file", {"path": path}))
    assert results[0].error_code == "path_denied"


def test_symlink_cannot_escape_workspace(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "secret").write_text("outside")
    (tmp_path / "link").symlink_to(outside, target_is_directory=True)
    results, _ = execute(
        tmp_path,
        call("read_file", {"path": "link/secret"}, "r"),
        call("write_file", {"path": "link/new", "content": "bad"}, "w"),
    )
    assert all(result.error_code == "path_denied" for result in results)
    assert not (outside / "new").exists()


@pytest.mark.parametrize(
    "arguments",
    [
        {"path": "x", "max_lines": 0},
        {"path": "x", "surprise": True},
        ["x"],
        None,
    ],
)
def test_schema_errors_do_not_execute(tmp_path, arguments):
    results, _ = execute(tmp_path, call("read_file", arguments))
    assert results[0].error_code == "invalid_arguments"


def test_read_and_search_utf8_and_skipped_directories(tmp_path):
    (tmp_path / "code.py").write_text("第一行\nneedle\n最后一行\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/private").write_text("needle")
    results, _ = execute(
        tmp_path,
        call("read_file", {"path": "code.py", "start_line": 2, "max_lines": 1}, "r"),
        call("search_code", {"pattern": "needle"}, "s"),
    )
    assert results[0].content["text"] == "2: needle"
    assert results[0].truncated
    assert results[0].content["sha256"] == content_hash((tmp_path / "code.py").read_bytes())
    assert len(results[1].content["matches"]) == 1


def test_write_requires_current_hash_and_preserves_mode(tmp_path):
    path = tmp_path / "code.py"
    path.write_text("old")
    path.chmod(0o755)
    results, _ = execute(
        tmp_path,
        call("write_file", {"path": "code.py", "content": "bad"}, "bad"),
        call(
            "write_file",
            {"path": "code.py", "content": "new", "expected_hash": content_hash(b"old")},
            "good",
        ),
    )
    assert results[0].error_code == "file_conflict"
    assert results[1].status == "ok"
    assert path.read_text() == "new"
    assert path.stat().st_mode & 0o777 == 0o755


def test_file_changed_during_approval_is_not_overwritten(tmp_path):
    path = tmp_path / "code.py"
    path.write_text("original")
    approval = Approval(on_request=lambda request: path.write_text("user edit"))
    results, _ = execute(
        tmp_path,
        call(
            "write_file",
            {
                "path": "code.py",
                "content": "agent edit",
                "expected_hash": content_hash(b"original"),
            },
        ),
        approval=approval,
    )
    assert results[0].error_code == "file_conflict"
    assert path.read_text() == "user edit"


def test_new_file_created_during_approval_is_not_overwritten(tmp_path):
    path = tmp_path / "new.py"
    approval = Approval(on_request=lambda request: path.write_text("user file"))
    results, _ = execute(
        tmp_path, call("write_file", {"path": "new.py", "content": "agent"}), approval=approval
    )
    assert results[0].error_code == "file_conflict"
    assert path.read_text() == "user file"


def test_read_binary_and_fifo_are_rejected(tmp_path):
    (tmp_path / "binary").write_bytes(b"\0\xff")
    os.mkfifo(tmp_path / "fifo")
    results, _ = execute(
        tmp_path,
        call("read_file", {"path": "binary"}, "b"),
        call("read_file", {"path": "fifo"}, "f"),
    )
    assert results[0].error_code == "binary_file"
    assert results[1].error_code == "not_regular"


def test_large_output_is_bounded_and_still_valid_json(tmp_path):
    (tmp_path / "large.txt").write_text("中文字" * 10000)
    results, _ = execute(tmp_path, call("read_file", {"path": "large.txt"}), max_result_bytes=2048)
    result = results[0]
    assert result.truncated
    assert len(result.message().content.encode()) <= 2048
    assert result.content["sha256"] == content_hash((tmp_path / "large.txt").read_bytes())


def test_command_has_no_implicit_shell_or_model_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIASSISTANT_API_KEY", "secret-test-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret-test-key")
    program = (
        "import os,sys; assert 'OMNIASSISTANT_API_KEY' not in os.environ; "
        "assert 'DEEPSEEK_API_KEY' not in os.environ; print(sys.argv[1])"
    )
    results, _ = execute(
        tmp_path,
        call("execute_command", {"argv": [sys.executable, "-c", program, "$(touch injected)"]}),
    )
    assert results[0].status == "ok"
    assert "$(touch injected)" in results[0].content["stdout"]
    assert not (tmp_path / "injected").exists()


def test_command_nonzero_and_large_dual_output(tmp_path):
    results, _ = execute(
        tmp_path,
        call(
            "execute_command",
            {
                "argv": [
                    sys.executable,
                    "-c",
                    "import sys; print('a'*100000); print('b'*100000,file=sys.stderr); sys.exit(3)",
                ]
            },
        ),
    )
    assert results[0].status == "error"
    assert results[0].content["exit_code"] == 3
    assert results[0].truncated
    assert len(results[0].message().content.encode()) <= 20480


def test_timeout_stops_descendants_in_same_process_group(tmp_path):
    program = (
        "import subprocess,sys,signal; "
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
        "open('child-pid','w').write(str(child.pid)); "
        "signal.signal(signal.SIGTERM, lambda *args: (child.wait(),sys.exit(0))); "
        "child.wait()"
    )
    results, _ = execute(
        tmp_path, call("execute_command", {"argv": [sys.executable, "-c", program]}), timeout=0.4
    )
    assert results[0].status == "timeout"
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "child-pid").read_text()), 0)


def test_timeout_kills_child_process(tmp_path):
    pid_file = tmp_path / "pid"
    program = "import os,time; open('pid','w').write(str(os.getpid())); time.sleep(30)"
    results, _ = execute(
        tmp_path, call("execute_command", {"argv": [sys.executable, "-c", program]}), timeout=0.3
    )
    assert results[0].status == "timeout"
    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_command_cancel_stops_current_and_remaining_calls(tmp_path):
    async def scenario():
        sink = MemorySink()
        executor = ToolScheduler(
            ToolExecutor(coding_tools(), Approval(), RunEvents(sink, "s", "r"))
        )
        context = ToolContext(tmp_path, "s", "r", 1, 30, execution=LocalWorkspace(tmp_path))
        calls = (
            call(
                "execute_command",
                {
                    "argv": [
                        sys.executable,
                        "-c",
                        "import os,time; open('pid','w').write(str(os.getpid())); time.sleep(30)",
                    ]
                },
                "run",
            ),
            call("write_file", {"path": "must-not-exist", "content": "x"}, "write"),
        )
        task = asyncio.create_task(executor.execute_batch(calls, context))
        async with asyncio.timeout(3):
            while not (tmp_path / "pid").exists():
                await asyncio.sleep(0.01)
        task.cancel()
        results = await task
        assert [result.status for result in results] == ["cancelled", "cancelled"]
        pid = int((tmp_path / "pid").read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert not (tmp_path / "must-not-exist").exists()

    asyncio.run(scenario())


def test_registry_rejects_duplicates_and_mutation():
    from omniassistant.tools.files import ReadFile

    registry = coding_tools()
    with pytest.raises(ValueError, match="Duplicate"):
        registry.register(ReadFile())
    registry.freeze()
    with pytest.raises(ValueError, match="frozen"):
        registry.register(ReadFile())
