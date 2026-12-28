"""One source of definitions for built-in CLI commands."""

from omniassistant.commands.registry import CommandRegistry, CommandSpec, ParameterSpec


def builtin_registry() -> CommandRegistry:
    registry = CommandRegistry()
    for name, description, kind in (
        ("new", "Start a new session", "host"),
        ("exit", "Exit the CLI", "host"),
        ("context", "Show context usage", "query"),
        ("status", "Show session and runtime status", "query"),
        ("help", "List available commands", "query"),
        ("skills", "List available Skills and load diagnostics", "query"),
        ("mcp", "List discovered MCP tools and definition versions", "query"),
        ("config", "Show effective configuration and sources", "query"),
        ("permissions", "Show permission rules and mode", "query"),
        ("exit-plan", "Leave Plan mode without executing a plan", "control"),
    ):
        registry.register(
            CommandSpec(
                f"/{name}",
                description,
                f"/{name}",
                kind,
                requires_session=name not in ("help", "skills", "mcp", "config", "new", "exit"),
            )
        )
    selector = ParameterSpec("selector")
    plan = (ParameterSpec("plan_id"), ParameterSpec("version", "positive_integer"))
    text = ParameterSpec("text", remainder=True)
    for spec in (
        CommandSpec(
            "/resume",
            "Restore a session",
            "/resume [ID|last]",
            "host",
            (selector,),
            (0, 1),
            requires_session=False,
        ),
        CommandSpec(
            "/plan",
            "Enter Plan mode or view a plan",
            "/plan [PLAN_ID VERSION]",
            "control",
            plan,
            (0, 2),
        ),
        CommandSpec(
            "/revise-plan",
            "Create a revised plan version",
            "/revise-plan PLAN_ID VERSION NEW_TEXT",
            "control",
            (*plan, text),
            (3,),
        ),
        CommandSpec(
            "/reject-plan",
            "Reject a plan version",
            "/reject-plan PLAN_ID VERSION",
            "control",
            plan,
            (2,),
        ),
        CommandSpec(
            "/approve-plan",
            "Confirm an exact plan version",
            "/approve-plan PLAN_ID VERSION",
            "execution",
            plan,
            (2,),
        ),
        CommandSpec(
            "/compact",
            "Summarize conversation history",
            "/compact [FOCUS]",
            "execution",
            (text,),
            (0, 1),
        ),
    ):
        registry.register(spec)
    registry.freeze()
    return registry


BUILTIN_COMMANDS = builtin_registry()
