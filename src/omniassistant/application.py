"""Route host input and typed execution intents without presentation or session ownership."""

from collections.abc import Callable
from dataclasses import replace

from omniassistant.commands.builtins import BUILTIN_COMMANDS
from omniassistant.commands.handlers import CommandContext, handle_command
from omniassistant.commands.services import RuntimeCommandServices
from omniassistant.contracts.commands import (
    CommandData,
    CommandError,
    CommandHost,
    CommandRequest,
    HostActionResult,
)
from omniassistant.contracts.modes import RunMode, validate_mode
from omniassistant.contracts.requests import CompactIntent, ConfirmPlanIntent, TaskIntent
from omniassistant.contracts.runs import ResolvedConfig, RunResult
from omniassistant.runtime.query_engine import QueryEngine
from omniassistant.sessions.transcript import Session
from omniassistant.skills import SkillError


async def execute(
    engine: QueryEngine, session: Session, intent: TaskIntent | CompactIntent | ConfirmPlanIntent
) -> RunResult:
    if isinstance(intent, CompactIntent):
        return await engine.compact(session, intent)
    if isinstance(intent, ConfirmPlanIntent):
        return await engine.confirm_plan(session, intent)
    if isinstance(intent, TaskIntent):
        return await engine.submit(session, intent)
    raise TypeError("Unsupported execution intent.")


class Application:
    """Route host input; the host owns session replacement and presentation."""

    def __init__(
        self,
        engine: QueryEngine,
        configuration: ResolvedConfig,
        environment: str,
        *,
        host: CommandHost = "cli",
        initial_mode: RunMode | None = None,
        prepare_execution: Callable[[], None] | None = None,
        default_skills: tuple[str, ...] = (),
    ):
        if initial_mode is not None:
            validate_mode(initial_mode)
        self.engine = engine
        self.configuration = configuration
        self.environment = environment
        self.host = host
        self.services = RuntimeCommandServices(engine)
        self.default_skills = default_skills
        self._initial_mode = initial_mode
        self._mode_override = initial_mode
        self._prepare_execution = prepare_execution

    def mode(self, session: Session) -> RunMode:
        return self._mode_override or (
            session.control_state.mode if session.control_state else "execute"
        )

    def reset_session(self) -> None:
        """A host replaced the session; restore its explicit startup mode preference."""
        self._mode_override = self._initial_mode

    async def handle(
        self, session: Session, value: str | CommandRequest
    ) -> CommandData | HostActionResult | RunResult:
        if isinstance(value, str):
            if not value.strip():
                raise CommandError("invalid_arguments", "", "Input must not be empty.")
            request = BUILTIN_COMMANDS.parse(
                value,
                host=self.host,
                running=self.services.running,
                has_session=session is not None,
            )
            if request is None:
                intent = TaskIntent(value, self.configuration.values, mode=self.mode(session))
        else:
            request = value
        if request is not None:
            spec = BUILTIN_COMMANDS.resolve(
                request.name,
                host=self.host,
                running=self.services.running,
                has_session=session is not None,
            )
            spec.validate_arguments(request.arguments)
            if spec.kind == "host":
                return HostActionResult(request.name, request.name[1:], request.arguments.selector)
            if spec.kind != "execution":
                result = handle_command(
                    request,
                    CommandContext(
                        session,
                        self.configuration,
                        self.services,
                        self.mode(session),
                        self.environment,
                        self.host,
                        self.default_skills,
                    ),
                )
                if result.mode_changed:
                    self._mode_override = None
                return result
            if request.name == "/compact":
                intent = CompactIntent(request.arguments.text, self.configuration.values)
            elif request.name == "/approve-plan":
                intent = ConfirmPlanIntent(request.arguments.plan, self.configuration.values)
            else:
                raise CommandError("unavailable_state", request.name, "No execution route.")
        intent = replace(intent, configuration=self.configuration, skills=self.default_skills)
        try:
            self.engine.skill_catalog.select(intent.skills)
        except SkillError as error:
            raise CommandError(
                "invalid_arguments",
                request.name if request else "--skill",
                str(error),
                reason=error.code,
            ) from error
        if self._prepare_execution is not None:
            self._prepare_execution()
        result = await execute(self.engine, session, intent)
        self._mode_override = None
        return result
