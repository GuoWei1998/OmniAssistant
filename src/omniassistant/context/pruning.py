"""Replace large, older tool observations without changing call grouping."""

import json
from dataclasses import replace

from omniassistant.contracts.messages import Message


def replacements(history: list[Message], stop: int) -> dict[int, Message]:
    changes = {}
    calls = {}
    for index, message in enumerate(history[:stop]):
        if message.role == "assistant":
            calls = {call.call_id: call for call in message.tool_calls}
        if message.role != "tool":
            continue
        raw = message.content.encode()
        if len(raw) <= 2048:
            continue
        call = calls.get(message.tool_call_id)
        result = json.loads(message.content)
        if result.get("cleared"):
            continue
        short = {
            "cleared": True,
            "tool": call.name if call else None,
            "args": call.arguments_json[:256] if call else None,
            "status": result.get("status"),
            "exit_code": result.get("content", {}).get("exit_code"),
            "head": raw[:1024].decode(errors="ignore"),
            "tail": raw[-512:].decode(errors="ignore"),
            "note": "旧输出已清理。如需原文，请重新调用工具（文件内容可能已变化）。",
        }
        content = json.dumps(short, ensure_ascii=False)
        if len(content.encode()) < len(raw):
            changes[index] = replace(message, content=content)
    return changes
