"""CLI wiring and human approval; no agent decisions live here."""

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

from omniassistant import __version__
from omniassistant.commands.services import public_plan
from omniassistant.contracts.commands import CommandData, CommandError, HostActionResult
from omniassistant.contracts.plan_review import PlanReviewDecision
from omniassistant.contracts.runs import RunResult
from omniassistant.entrypoints.cli_bootstrap import cli_application
from omniassistant.errors import EventLogError
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.permissions.protocol import ApprovalRequest
from omniassistant.services.api.deepseek import DeepSeekProvider
from omniassistant.sessions.service import INTERRUPTED
from omniassistant.sessions.transcript import Session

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
    elif kind in {"task.started", "task.finished"}:
        print(
            f"[subagent] {data['task_id']} "
            + (
                "running" if kind == "task.started" else f"{data['status']} ({data['stop_reason']})"
            ),
            file=sys.stderr,
        )
    elif kind == "task.progress":
        print(
            f"[subagent:{data['task_id'][:8]}] step {data['child_step']} "
            f"{data['event']} {data.get('name') or data.get('status') or ''}",
            file=sys.stderr,
        )
    elif kind == "hook.finished":
        print(
            f"[hook] {data['hook_id']} {data['status']}"
            + (f" ({data['error_code']})" if data.get("error_code") else ""),
            file=sys.stderr,
        )
    elif kind == "tool.finished":
        detail = data["content"]
        summary = detail.get("message", "")
        if "exit_code" in detail:
            summary = f"exit_code={detail['exit_code']}"
        print(f"[tool] {data['status']} {summary}", file=sys.stderr)


def show_plan(plan, as_json=False):
    """Display the reviewable plan, never its private dependency evidence."""
    visible = plan if isinstance(plan, dict) else public_plan(plan)
    if as_json:
        print(json.dumps(visible, ensure_ascii=False, indent=2), file=sys.stderr)
        return
    states = {
        "pending": "待确认",
        "approved": "已确认",
        "rejected": "已拒绝",
        "invalidated": "不可执行",
    }
    print(
        f"Plan: {visible['plan_id']} v{visible['version']} [{states[visible['status']]}]",
        file=sys.stderr,
    )
    if visible["reason"]:
        reasons = {
            "input_listing_incomplete": (
                "搜索范围过大，文件列表不完整；可讨论，但执行前需缩小范围重新规划。"
            ),
            "input_unavailable": "部分输入无法核验；可讨论，但暂不能执行。",
            "no_input_evidence": "没有可核验的文件输入；本计划仅供讨论。",
            "user_exited_plan": "已手动退出规划，未执行此计划。",
            "user_rejected": "你已拒绝此版本。",
        }
        print(reasons.get(visible["reason"], f"原因：{visible['reason']}"), file=sys.stderr)
    print("\n" + visible["text"], file=sys.stderr)


def show_command_result(result: CommandData, as_json: bool):
    if as_json:
        print(json.dumps(asdict(result), ensure_ascii=False), file=sys.stderr)
    elif "plan_id" in result.data:
        show_plan(result.data)
    elif result.command == "/help":
        print(", ".join(command["name"] for command in result.data["commands"]), file=sys.stderr)
    else:
        if set(result.data) != {"mode"}:
            print(json.dumps(result.data, ensure_ascii=False, indent=2), file=sys.stderr)
        if result.message:
            print(result.message, file=sys.stderr)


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
    store = JournalRepository(arguments.workspace / ".omniassistant/sessions")
    session = (
        store.load(arguments.workspace, arguments.resume)
        if arguments.resume
        else Session(arguments.workspace)
    )
    if session.interrupted and not arguments.json:
        print(INTERRUPTED, file=sys.stderr)
    if not arguments.task and not sys.stdin.isatty():
        raise ValueError("Pass a task argument when stdin is not interactive.")

    async with cli_application(
        arguments,
        approval=TerminalApproval(),
        plan_reviewer=TerminalPlanReview(),
        observer=show_progress,
        provider_factory=DeepSeekProvider,
    ) as application:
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
                result = await application.handle(session, task)
                if isinstance(result, HostActionResult):
                    match result.action:
                        case "new":
                            session = Session(arguments.workspace)
                            application.reset_session()
                        case "resume":
                            try:
                                session = store.load(arguments.workspace, result.selector or "last")
                            except (ValueError, OSError) as error:
                                raise CommandError(
                                    "unavailable_state",
                                    result.command,
                                    "Unable to restore the requested session.",
                                    reason="session_restore_failed",
                                ) from error
                            application.reset_session()
                            if session.interrupted and not arguments.json:
                                print(INTERRUPTED, file=sys.stderr)
                    if arguments.json:
                        print(json.dumps(asdict(result), ensure_ascii=False), file=sys.stderr)
                    if result.action == "exit":
                        return exit_code
                elif isinstance(result, CommandData):
                    show_command_result(result, arguments.json)
                else:
                    show_result(result, arguments.json)
                    exit_code = EXIT_CODES[result.status]
                    if result.status == "cancelled":
                        return exit_code
            except CommandError as error:
                if arguments.json:
                    print(json.dumps(asdict(error.result), ensure_ascii=False), file=sys.stderr)
                else:
                    print(str(error), file=sys.stderr)
                if arguments.task:
                    return 1
                continue
            except EventLogError:
                # A failed audit trail must stop this host, not accept another operation.
                raise
            except (ValueError, OSError) as error:
                if arguments.task:
                    raise
                print(str(error), file=sys.stderr)
                continue
            if arguments.task:
                return exit_code


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="A coding agent for trusted local repositories.")
    result.add_argument("task", nargs="?", help="Task text; omit for an interactive session")
    result.add_argument("--workspace", type=Path, default=Path.cwd())
    result.add_argument(
        "--skill",
        action="append",
        default=[],
        metavar="ID",
        help="Select a startup-frozen Skill for each task (repeatable)",
    )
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
