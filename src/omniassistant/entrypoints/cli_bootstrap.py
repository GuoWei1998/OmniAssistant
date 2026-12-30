"""CLI dependency assembly and resource ownership, separate from the terminal loop."""

from contextlib import asynccontextmanager

from omniassistant.application import Application
from omniassistant.bootstrap import build_engine
from omniassistant.config import Settings
from omniassistant.configuration import ConfigService
from omniassistant.hooks.builtins import builtin_registry
from omniassistant.integrations.mcp.tools import register_mcp_tools
from omniassistant.permissions.service import PermissionService
from omniassistant.services.api.deepseek import model_capabilities
from omniassistant.services.workspace.agent_env import AgentEnvWorkspace, http_base, transfer_paths
from omniassistant.services.workspace.local import LocalWorkspace
from omniassistant.skills import SkillCatalog
from omniassistant.tools import coding_tools


class _DeferredProvider:
    """Local queries need metadata; create a credentialed client only for execution."""

    def __init__(self, factory, settings, config):
        self._factory = factory
        self._settings = settings
        self._config = config
        self._provider = None

    def start(self):
        if self._provider is None:
            self._provider = self._factory(
                self._settings.api_key,
                self._settings.base_url,
                context_window=self._config.context_window,
                thinking=self._config.thinking,
            )

    def capabilities(self, model):
        if self._provider is not None:
            return self._provider.capabilities(model)
        return model_capabilities(model, self._config.context_window)

    async def complete(self, request):
        self.start()
        return await self._provider.complete(request)

    async def aclose(self):
        if self._provider is not None:
            await self._provider.aclose()


@asynccontextmanager
async def cli_application(arguments, *, approval, plan_reviewer, observer, provider_factory):
    settings = Settings.load(arguments.env_file)
    overrides = {
        "model": arguments.model,
        "max_steps": arguments.max_steps,
        "model_timeout_s": arguments.model_timeout,
        "tool_timeout_s": arguments.tool_timeout,
        "max_output_tokens": arguments.max_output_tokens,
    }
    resolved = ConfigService.for_host(
        settings,
        host_defaults={"max_steps": 20},
        request={name: value for name, value in overrides.items() if value is not None},
        request_source="cli",
    )
    manager_url = arguments.agent_env_url or settings.agent_env_url
    environment = arguments.execution or ("sandbox" if manager_url else "local")

    def execution_factory(session, events):
        return LocalWorkspace(session.workspace)

    if environment == "sandbox":
        if not manager_url:
            raise ValueError(
                "Sandbox mode requires --agent-env-url or OMNIASSISTANT_AGENT_ENV_URL."
            )
        manager_url = http_base(manager_url)
        uploads, exports = transfer_paths(arguments.upload), transfer_paths(arguments.export)
        if resolved.values.tool_timeout_s > 300:
            raise ValueError("Sandbox tool timeout cannot exceed 300 seconds.")

        def execution_factory(session, events):
            return AgentEnvWorkspace(
                manager_url,
                session.workspace,
                events,
                uploads,
                exports,
                manager_token=settings.agent_env_token,
            )
    elif arguments.upload or arguments.export:
        raise ValueError("--upload and --export require sandbox mode.")

    provider = _DeferredProvider(provider_factory, settings, resolved.values)
    try:
        registry = await register_mcp_tools(coding_tools(), settings.mcp_servers)
        runtime = build_engine(
            provider,
            registry,
            approval,
            plan_reviewer=plan_reviewer,
            plan_review_timeout_s=None,
            observer=observer,
            execution_factory=execution_factory,
            permissions=PermissionService(host_rules=settings.permission_rules),
            skill_catalog=SkillCatalog.discover(arguments.workspace.resolve()),
            hooks=builtin_registry(settings.hooks),
            task_limits=settings.task_limits if settings.subagents_enabled else None,
        )
        yield Application(
            runtime,
            resolved,
            environment,
            initial_mode=arguments.mode,
            prepare_execution=provider.start,
            default_skills=tuple(arguments.skill),
        )
    finally:
        await provider.aclose()
