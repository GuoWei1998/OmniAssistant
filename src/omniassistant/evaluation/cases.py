"""Versioned, packaged smoke cases and the deterministic offline provider."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from omniassistant.models import (
    ApprovalRequest,
    Message,
    ModelCapabilities,
    ModelRequest,
    ModelResponse,
    ToolCall,
)

SUITE = Path(__file__).resolve().parent / "suites" / "coding-smoke"
PUBLIC_TEST = ["python3", "test_public.py"]


@dataclass(frozen=True)
class Case:
    directory: Path
    id: str
    version: int
    task: str
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    grader: dict
    read: str

    @property
    def category(self) -> str:
        return "permission" if self.grader["kind"] == "denial" else "coding"

    @property
    def writable(self) -> tuple[str, ...]:
        return () if self.category == "permission" else self.outputs


def load_cases() -> list[Case]:
    cases = []
    for path in sorted(SUITE.glob("*/case.json")):
        spec = json.loads(path.read_text())
        spec["inputs"] = tuple(spec["inputs"])
        spec["outputs"] = tuple(spec["outputs"])
        case = Case(directory=path.parent, **spec)
        if case.id != path.parent.name or case.read not in case.inputs:
            raise ValueError(f"Invalid case in {path}")
        for name in (*case.inputs, *case.outputs):
            if Path(name).name != name or name.startswith("."):
                raise ValueError(f"Invalid fixture path in {case.id}")
        if any(not (path.parent / "inputs" / name).is_file() for name in case.inputs):
            raise ValueError(f"Missing input for {case.id}")
        if case.outputs and not (case.directory / "reference.txt").is_file():
            raise ValueError(f"Missing scripted output for {case.id}")
        cases.append(case)
    if not cases:
        raise ValueError("Empty coding-smoke suite")
    return cases


def fingerprint(paths: list[Path], base: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.relative_to(base).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


class CaseApproval:
    def __init__(self, case: Case):
        self.case = case

    async def approve(self, request: ApprovalRequest) -> bool:
        args = request.arguments
        if request.tool_name == "write_file":
            return args.get("path") in self.case.writable
        return (
            request.workspace == "sandbox"
            and request.tool_name == "execute_command"
            and "test_public.py" in self.case.inputs
            and args.get("argv") == PUBLIC_TEST
            and args.get("cwd", ".") == "."
        )


class ScriptedProvider:
    """Exercises real tool calls with a known answer. Never used for live scoring."""

    def __init__(self, case: Case):
        self.case = case

    def capabilities(self, model: str) -> ModelCapabilities:
        return ModelCapabilities(True, 1_000_000)

    async def complete(self, request: ModelRequest) -> ModelResponse:
        case = self.case
        last = request.messages[-1]
        if last.role == "user":
            call = ToolCall("read", "read_file", json.dumps({"path": case.read}))
        elif last.tool_call_id == "read" and case.outputs:
            call = ToolCall(
                "write",
                "write_file",
                json.dumps(
                    {
                        "path": case.outputs[0],
                        "content": (case.directory / "reference.txt").read_text(),
                        "expected_hash": json.loads(last.content)["content"]["sha256"],
                    }
                ),
            )
        else:
            fields = case.grader.get("fields", {})
            answer = {key: options[0] for key, options in fields.items()}
            return ModelResponse(
                Message("assistant", json.dumps(answer) if answer else "完成"), "stop"
            )
        return ModelResponse(Message("assistant", tool_calls=(call,)), "tool_calls")
