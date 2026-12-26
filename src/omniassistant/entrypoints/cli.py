"""CLI wiring and human approval; no agent decisions live here."""

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, replace
from pathlib import Path

from omniassistant import __version__
from omniassistant.application import execute
from omniassistant.bootstrap import build_engine
from omniassistant.commands.dispatcher import COMMANDS, CommandAction, dispatch
from omniassistant.config import Settings
from omniassistant.configuration import ConfigService
from omniassistant.contracts.modes import tool_available
from omniassistant.contracts.plan_review import PlanReviewDecision
from omniassistant.contracts.plans import PlanRef
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunResult
from omniassistant.errors import EventLogError
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.permissions.protocol import ApprovalRequest
from omniassistant.permissions.service import PermissionService
from omniassistant.services.api.deepseek import DeepSeekProvider
from omniassistant.services.workspace.agent_env import AgentEnvWorkspace, http_base, transfer_paths
from omniassistant.services.workspace.local import LocalWorkspace
from omniassistant.sessions.service import INTERRUPTED
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools

EXIT_CODES = {"completed": 0, "failed": 1, "limited": 2, "cancelled": 130}


async def read_line(prompt: str) -> str:
    """POSIX stdin readiness keeps prompts cancellable without blocked worker threads."""
    print(prompt, end="", flush=True, file=sys.stderr)
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    descriptor = sys.stdin.fileno()

    def readable():
        if not ready.done():
            ready.set_result(None)

    loop.add_reader(descriptor, readable)
    try:
        await ready
        line = sys.stdin.readline()
        if not line:
            raise EOFError
        return line.rstrip("\n")
    finally:
        loop.remove_reader(descriptor)


class TerminalApproval:
    async def approve(self, request: ApprovalRequest) -> bool:
        if not sys.stdin.isatty():
            return False
        print(f"\nApproval required: {request.tool_name}\n{request.preview}", file=sys.stderr)
        try:
            answer = await read_line("Allow this operation once? [y/N] ")
        except EOFError:
            return False
        return answer.strip().lower() in {"y", "yes"}


class TerminalPlanReview:
    async def review(self, request):
        plan = request.plan
        print(f"\nPlan: {plan.plan_id} v{plan.version}\n{plan.text}", file=sys.stderr)
        if plan.status != "pending":
            print(
                f"Discussion only: execution blocked ({plan.reason}). "
                "Choose revise to narrow the scope, or cancel.",
                file=sys.stderr,
            )
        if not sys.stdin.isatty():
            return PlanReviewDecision("cancel")
        try:
            answer = (
                (
                    await read_line(
                        "Plan decision: [a] approve and execute / [r] revise / [c] cancel: "
                    )
                )
                .strip()
                .lower()
            )
            if answer in ("a", "approve"):
                if plan.status != "pending":
                    return PlanReviewDecision(
                        "revise",
                        "Narrow the search scope and resolve "
                        "input evidence errors before requesting execution.",
                    )
                return PlanReviewDecision("approve")
            if answer in ("r", "revise"):
                return PlanReviewDecision("revise", await read_line("Feedback> "))
        except EOFError:
            pass
        return PlanReviewDecision("cancel")


def show_progress(event: dict):
    kind, data = event["type"], event["data"]
    if kind == "mode.changed":
        print(f"[mode] {data['mode']} ({data['phase']})", file=sys.stderr)
    elif kind == "plan.proposed" and data.get("reason"):
        print(
            f"[plan] Execution blocked: {data['reason']}; available for discussion. "
            "For truncated searches, use search_code.path on a smaller source directory.",
            file=sys.stderr,
        )
    elif kind == "step.started":
        print(f"[step {event['step_id']}] Requesting model…", file=sys.stderr)
    elif kind.startswith("context."):
        print(
            f"[{kind}] {data['before']} → {data['after']} tokens"
            + (f" ({data['error']})" if "error" in data else ""),
            file=sys.stderr,
        )
    elif kind == "tool.called":
        print(f"[tool] {data['name']}", file=sys.stderr)
    elif kind == "tool.finished":
        detail = data["content"]
        summary = detail.get("message", "")
        if "exit_code" in detail:
            summary = f"exit_code={detail['exit_code']}"
        print(f"[tool] {data['status']} {summary}", file=sys.stderr)


def show_plan(plan, as_json=False):
    """Display the reviewable plan, never its private dependency evidence."""
    visible = {
        key: getattr(plan, key)
        for key in (
            "plan_id",
            "version",
            "status",
            "reason",
            "text",
            "execution_run_id",
        )
    }
    if as_json:
        print(json.dumps(visible, ensure_ascii=False, indent=2), file=sys.stderr)
        return
    states = {
        "pending": "待确认",
        "approved": "已确认",
        "rejected": "已拒绝",
        "invalidated": "不可执行",
    }
    print(f"Plan: {plan.plan_id} v{plan.version} [{states[plan.status]}]", file=sys.stderr)
    if plan.reason:
        reasons = {
            "input_listing_incomplete": (
                "搜索范围过大，文件列表不完整；可讨论，但执行前需缩小范围重新规划。"
            ),
            "input_unavailable": "部分输入无法核验；可讨论，但暂不能执行。",
            "no_input_evidence": "没有可核验的文件输入；本计划仅供讨论。",
            "user_exited_plan": "已手动退出规划，未执行此计划。",
            "user_rejected": "你已拒绝此版本。",
        }
        print(reasons.get(plan.reason, f"原因：{plan.reason}"), file=sys.stderr)
    print("\n" + plan.text, file=sys.stderr)


def show_result(result: RunResult, as_json: bool):
    if as_json:
        from dataclasses import asdict

        print(json.dumps(asdict(result), ensure_ascii=False))
    else:
        if result.final_text:
            print(result.final_text)
        if result.error:
            print(result.error, file=sys.stderr)
        print(f"\n[{result.status}: {result.stop_reason}] steps={result.steps}", file=sys.stderr)
        print(f"Log: {result.log_path}", file=sys.stderr)
        if result.export_path:
            print(f"Export: {result.export_path}", file=sys.stderr)
        if result.plan:
            print(
                f"Plan: {result.plan.plan_id} v{result.plan.version} [{result.plan_status}]",
                file=sys.stderr,
            )
            if result.plan_status == "pending":
                print(
                    f"Review with /plan; confirm with /approve-plan "
                    f"{result.plan.plan_id} {result.plan.version}",
                    file=sys.stderr,
                )


async def run_cli(arguments: argparse.Namespace) -> int:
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
    config = resolved.values
    store = JournalRepository(arguments.workspace / ".omniassistant/sessions")
    session = (
        store.load(arguments.workspace, arguments.resume)
        if arguments.resume
        else Session(arguments.workspace)
    )
    if session.interrupted:
        print(INTERRUPTED, file=sys.stderr)
    if not arguments.task and not sys.stdin.isatty():
        raise ValueError("Pass a task argument when stdin is not interactive.")
    manager_url = arguments.agent_env_url or settings.agent_env_url
    execution_mode = arguments.execution or ("sandbox" if manager_url else "local")

    def execution_factory(session, events):
        return LocalWorkspace(session.workspace)

    if execution_mode == "sandbox":
        if not manager_url:
            raise ValueError(
                "Sandbox mode requires --agent-env-url or OMNIASSISTANT_AGENT_ENV_URL."
            )
        manager_url = http_base(manager_url)
        uploads, exports = transfer_paths(arguments.upload), transfer_paths(arguments.export)
        if config.tool_timeout_s > 300:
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

    provider = DeepSeekProvider(
        settings.api_key,
        settings.base_url,
        context_window=config.context_window,
        thinking=config.thinking,
    )
    runtime = build_engine(
        provider,
        coding_tools(),
        TerminalApproval(),
        plan_reviewer=TerminalPlanReview(),
        plan_review_timeout_s=None,
        observer=show_progress,
        execution_factory=execution_factory,
        permissions=PermissionService(host_rules=settings.permission_rules),
    )
    mode_override = arguments.mode

    def current_mode():
        return mode_override or (session.control_state.mode if session.control_state else "execute")

    try:
        runtime.context(session, config, execution_mode, mode=current_mode())
        if not arguments.task:
            print("OmniAssistant — /help for commands.", file=sys.stderr)
        exit_code = 0
        while True:
            try:
                task = arguments.task or (await read_line("\nYou> ")).strip()
            except EOFError:
                return exit_code
            if not task:
                continue
            try:
                intent = dispatch(task, config)
                if isinstance(intent, CommandAction):
                    match intent.name:
                        case "exit":
                            return exit_code
                        case "new":
                            session = Session(arguments.workspace)
                            mode_override = arguments.mode
                        case "resume":
                            session = store.load(arguments.workspace, intent.argument or "last")
                            mode_override = arguments.mode
                        case "context":
                            report = runtime.context(
                                session, config, execution_mode, mode=current_mode()
                            )
                            value = report.report(
                                session.history,
                                tuple(
                                    tool
                                    for tool in runtime.registry.schemas()
                                    if tool_available(current_mode(), tool.name)
                                ),
                                config,
                            )
                            print(json.dumps(value, indent=2), file=sys.stderr)
                        case "status":
                            value = runtime.state.select(asdict)
                            value.update(
                                session_id=session.session_id,
                                usable=session.usable,
                                mode=current_mode(),
                                next_mode=current_mode(),
                                last_run_mode=session.last_mode,
                                phase=session.control_state.phase
                                if session.control_state
                                else None,
                                execution_environment=execution_mode,
                                configuration=resolved.snapshot(),
                            )
                            latest = next(reversed(session.plans.values()), None)
                            value["plan"] = (
                                {
                                    key: getattr(latest, key)
                                    for key in (
                                        "plan_id",
                                        "version",
                                        "status",
                                        "reason",
                                        "execution_run_id",
                                    )
                                }
                                if latest
                                else None
                            )
                            print(json.dumps(value), file=sys.stderr)
                        case "help":
                            print(
                                ", ".join([*COMMANDS, "/compact", "/approve-plan"]), file=sys.stderr
                            )
                        case "exit-plan":
                            runtime.set_mode(session, "execute")
                            mode_override = None
                            print(
                                "Plan mode disabled. No plan was executed; "
                                "next input uses execute mode.",
                                file=sys.stderr,
                            )
                        case "plan" | "revise-plan" | "reject-plan":
                            if intent.name == "plan" and not intent.argument:
                                if current_mode() != "plan":
                                    runtime.set_mode(session, "plan")
                                    mode_override = None
                                    print(
                                        "Plan mode enabled. Next input is read-only.",
                                        file=sys.stderr,
                                    )
                                    if arguments.task:
                                        return exit_code
                                    continue
                                if not session.plans:
                                    print(
                                        "Plan mode enabled. No plan yet; "
                                        "enter a task to begin planning.",
                                        file=sys.stderr,
                                    )
                                    if arguments.task:
                                        return exit_code
                                    continue
                            values = intent.argument.split(maxsplit=2)
                            ref = None
                            if values:
                                if len(values) < 2:
                                    raise ValueError("Specify PLAN_ID VERSION.")
                                ref = PlanRef(values[0], int(values[1]))
                            if intent.name == "plan":
                                if len(values) > 2:
                                    raise ValueError("Use /plan [PLAN_ID VERSION].")
                                plan = runtime.get_plan(session, ref)
                            elif intent.name == "revise-plan":
                                if len(values) != 3:
                                    raise ValueError("Use /revise-plan PLAN_ID VERSION NEW_TEXT.")
                                plan = runtime.revise_plan(session, ref, values[2])
                            else:
                                if len(values) != 2:
                                    raise ValueError("Use /reject-plan PLAN_ID VERSION.")
                                plan = runtime.reject_plan(session, ref)
                            show_plan(plan, arguments.json)
                        case "config":
                            print(json.dumps(resolved.snapshot()), file=sys.stderr)
                        case "permissions":
                            print(
                                json.dumps(runtime.permissions.snapshot(mode=current_mode())),
                                file=sys.stderr,
                            )
                            print(
                                "File writes and commands require approval; explicit deny wins.",
                                file=sys.stderr,
                            )
                    if arguments.task:
                        return exit_code
                    continue
                intent = replace(intent, configuration=resolved)
                if isinstance(intent, TaskIntent):
                    intent = replace(intent, mode=current_mode())
                result = await execute(runtime, session, intent)
            except (ValueError, OSError, EventLogError) as error:
                if arguments.task:
                    raise
                print(str(error), file=sys.stderr)
                continue
            mode_override = None
            show_result(result, arguments.json)
            exit_code = EXIT_CODES[result.status]
            if arguments.task or result.status == "cancelled":
                return exit_code
    finally:
        await provider.aclose()


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="A coding agent for trusted local repositories.")
    result.add_argument("task", nargs="?", help="Task text; omit for an interactive session")
    result.add_argument("--workspace", type=Path, default=Path.cwd())
    result.add_argument("--resume", metavar="ID|last", help="Resume a saved workspace session")
    result.add_argument("--env-file", default=".env", help="Explicit local dotenv file")
    result.add_argument("--model", help="DeepSeek model ID")
    result.add_argument(
        "--execution",
        choices=("local", "sandbox"),
        help="Use sandbox by default when a manager URL is configured",
    )
    result.add_argument("--agent-env-url", help="Agent-env Manager base URL")
    result.add_argument(
        "--upload",
        action="append",
        default=[],
        metavar="FILE",
        help="Upload a workspace-relative file at sandbox startup (repeatable)",
    )
    result.add_argument(
        "--export",
        action="append",
        default=[],
        metavar="FILE",
        help="Export a sandbox file after a completed run (repeatable)",
    )
    result.add_argument("--max-steps", type=int)
    result.add_argument(
        "--mode",
        choices=("execute", "plan"),
        default=None,
        help=(
            "Initial mode; defaults to the saved session mode or execute. "
            "Plan requires explicit review before execution."
        ),
    )
    result.add_argument("--model-timeout", type=float)
    result.add_argument("--tool-timeout", type=float)
    result.add_argument("--max-output-tokens", type=int)
    result.add_argument("--json", action="store_true", help="Print RunResult as JSON on stdout")
    result.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return result


def main(argv: list[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    try:
        return asyncio.run(run_cli(arguments))
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError, EventLogError) as error:
        print(f"Configuration error: {error}", file=sys.stderr)
        return 1
