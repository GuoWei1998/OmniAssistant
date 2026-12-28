"""Queries and idle-session controls. Handlers return data and never render it."""

from dataclasses import dataclass
from types import MappingProxyType

from omniassistant.commands.builtins import BUILTIN_COMMANDS
from omniassistant.commands.services import CommandServices, public_plan
from omniassistant.contracts.commands import CommandData, CommandError, CommandHost, CommandRequest
from omniassistant.contracts.modes import RunMode
from omniassistant.contracts.runs import ResolvedConfig
from omniassistant.errors import ContextLimitError, ContextSourceError
from omniassistant.plans import PlanError
from omniassistant.sessions.transcript import Session
from omniassistant.skills import SkillError


@dataclass(frozen=True)
class CommandContext:
    session: Session
    configuration: ResolvedConfig
    services: CommandServices
    mode: RunMode
    environment: str
    host: CommandHost = "cli"
    skills: tuple[str, ...] = ()


def _help(request, context):
    commands = [
        {"name": spec.name, "description": spec.description, "usage": spec.usage}
        for spec in BUILTIN_COMMANDS.specs(context.host)
    ]
    return CommandData(request.name, {"commands": commands})


def _mcp(request, context):
    return CommandData(request.name, context.services.mcp())


def _skills(request, context):
    return CommandData(request.name, context.services.skills())


def _config(request, context):
    return CommandData(request.name, context.configuration.snapshot())


def _permissions(request, context):
    return CommandData(
        request.name,
        context.services.permissions(context.mode),
        "File writes and commands require approval; explicit deny wins.",
    )


def _status(request, context):
    session = context.session
    value = context.services.status()
    latest = next(reversed(session.plans.values()), None)
    # Do not disclose another owner's plan even if the session projection is malformed.
    value.update(
        session_id=session.session_id,
        usable=session.usable,
        mode=context.mode,
        next_mode=context.mode,
        last_run_mode=session.last_mode,
        phase=session.control_state.phase if session.control_state else None,
        execution_environment=context.environment,
        configuration=context.configuration.snapshot(),
        skills=[{"id": b.source_id, "digest": b.digest} for b in session.context_snapshot.skills]
        if session.context_snapshot
        else [],
        plan=public_plan(latest, include_text=False)
        if latest and latest.owner_id == session.user_id
        else None,
    )
    return CommandData(request.name, value)


def _context(request, context):
    return CommandData(
        request.name,
        context.services.context_usage(
            context.session,
            context.configuration.values,
            context.environment,
            context.mode,
            skills=context.skills,
        ),
    )


def _plan(request, context):
    ref = request.arguments.plan
    if ref is None and context.mode != "plan":
        context.services.set_mode(context.session, "plan")
        return CommandData(
            request.name,
            {"mode": "plan"},
            "Plan mode enabled. Next input is read-only.",
            mode_changed=True,
        )
    if ref is None and not context.session.plans:
        return CommandData(
            request.name,
            {"mode": "plan"},
            "Plan mode enabled. No plan yet; enter a task to begin planning.",
        )
    return CommandData(request.name, public_plan(context.services.get_plan(context.session, ref)))


def _exit_plan(request, context):
    context.services.set_mode(context.session, "execute")
    return CommandData(
        request.name,
        {"mode": "execute"},
        "Plan mode disabled. No plan was executed; next input uses execute mode.",
        mode_changed=True,
    )


def _revise_plan(request, context):
    ref = _required_plan(request)
    plan = context.services.revise_plan(context.session, ref, request.arguments.text)
    return CommandData(request.name, public_plan(plan))


def _reject_plan(request, context):
    plan = context.services.reject_plan(context.session, _required_plan(request))
    return CommandData(request.name, public_plan(plan))


def _required_plan(request):
    if request.arguments.plan is None:
        raise CommandError("invalid_arguments", request.name, "Specify PLAN_ID VERSION.")
    return request.arguments.plan


HANDLERS = MappingProxyType(
    {
        "/help": _help,
        "/skills": _skills,
        "/mcp": _mcp,
        "/config": _config,
        "/permissions": _permissions,
        "/status": _status,
        "/context": _context,
        "/plan": _plan,
        "/exit-plan": _exit_plan,
        "/revise-plan": _revise_plan,
        "/reject-plan": _reject_plan,
    }
)


def handle_command(request: CommandRequest, context: CommandContext) -> CommandData:
    spec = BUILTIN_COMMANDS.resolve(
        request.name,
        host=context.host,
        running=context.services.running,
        has_session=context.session is not None,
    )
    spec.validate_arguments(request.arguments)
    handler = HANDLERS.get(spec.name)
    if handler is None:
        raise CommandError(
            "unavailable_state", request.name, "This command requires a host or execution route."
        )
    try:
        return handler(request, context)
    except SkillError as error:
        raise CommandError(
            "invalid_arguments", request.name, str(error), reason=error.code
        ) from error
    except (ContextLimitError, ContextSourceError) as error:
        raise CommandError(
            "unavailable_state",
            request.name,
            str(error),
            reason=getattr(error, "code", "context_budget"),
        ) from error
    except PlanError as error:
        code = "invalid_arguments" if error.code == "plan_invalid_text" else "unavailable_state"
        raise CommandError(code, request.name, str(error), spec.usage, reason=error.code) from error
