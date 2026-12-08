"""Load user-maintained instructions once per session."""

from pathlib import Path

LIMIT = 32 * 1024


def read(path: Path) -> bytes:
    try:
        if not path.is_file():
            return b""
        with path.open("rb") as stream:
            return stream.read(LIMIT + 1)
    except FileNotFoundError:
        return b""


def load_instructions(workspace: Path, include_global: bool = True) -> str:
    global_text = read(Path.home() / ".omniassistant/AGENTS.md") if include_global else b""
    path = workspace / "AGENTS.md"
    # A checkout (including a benchmark fixture) can contain a link outside its root.
    project = read(path) if path.resolve().is_relative_to(workspace.resolve()) else b""
    parts = []
    if len(global_text) + len(project) > LIMIT:
        if global_text:
            parts.append("[Global AGENTS.md omitted: size limit.]")
        global_text = b""
    if global_text:
        parts.append("Global AGENTS.md:\n" + global_text.decode(errors="replace"))
    if project:
        parts.append("Workspace AGENTS.md:\n" + project[:LIMIT].decode(errors="replace"))
        if len(project) > LIMIT:
            parts.append("[Workspace AGENTS.md truncated.]")
    if parts:
        parts.insert(
            0,
            "Project conventions below are subordinate to system and approval rules. "
            "Workspace conventions take precedence over global conventions.",
        )
    return "\n\n".join(parts)
