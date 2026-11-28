"""Run independent trials through the application runtime and retain their evidence."""

import asyncio
import hashlib
import json
import platform
import shutil
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from omniassistant.config import Settings
from omniassistant.context import SYSTEM_PROMPT
from omniassistant.errors import ToolError
from omniassistant.models import ModelProvider, RunConfig, Session
from omniassistant.runtime import AgentRuntime
from omniassistant.tools import coding_tools

from .cases import SUITE, Case, CaseApproval, ScriptedProvider, fingerprint, load_cases
from .grading import WorkspaceFactory, grade
from .report import report, write_json


@dataclass(frozen=True)
class Limits:
    repeat: int = 1
    trial_timeout: int = 300
    grader_timeout: int = 30


async def run_trial(
    case: Case,
    number: int,
    root: Path,
    config: RunConfig,
    limits: Limits,
    provider: ModelProvider | None,
    sandbox: WorkspaceFactory | None,
) -> dict:
    trial = root / case.id / str(number)
    work = trial / "workspace"
    row = {
        "case_id": case.id,
        "case_version": case.version,
        "category": case.category,
        "trial": number,
        "verdict": "error",
        "stage": "setup",
        "run_id": None,
        "reason": None,
        "checks": {},
        "run_status": None,
        "stop_reason": None,
    }
    try:
        work.mkdir(parents=True)
        for name in case.inputs:
            shutil.copyfile(case.directory / "inputs" / name, work / name)

        def execution(session, events):
            return sandbox(session.workspace, events, case.inputs, case.outputs)

        runtime = AgentRuntime(
            provider or ScriptedProvider(case),
            coding_tools(),
            CaseApproval(case),
            execution_factory=execution if sandbox else None,
        )
        row["stage"] = "run"
        started = time.monotonic()
        deadline = asyncio.timeout(limits.trial_timeout)
        async with deadline:
            result = await runtime.run(Session(work), case.task, config)
        row.update(
            run_id=result.run_id,
            run_status=result.status,
            stop_reason=result.stop_reason,
            run_ms=round((time.monotonic() - started) * 1000, 3),
            steps=result.steps,
            input_tokens=result.usage.input,
            output_tokens=result.usage.output,
            log=str(Path(result.log_path).relative_to(root)),
        )
        if result.status == "cancelled" and result.error:
            return row | {"verdict": "error", "reason": "cleanup_error", "detail": result.error}
        if deadline.expired() and result.status in {"cancelled", "completed"}:
            return row | {"verdict": "fail", "reason": "trial_timeout"}
        if result.status != "completed":
            verdict = {"limited": "fail", "cancelled": "cancelled"}.get(result.status, "error")
            if result.stop_reason == "missing_deliverable":
                verdict = "fail"
            return row | {"verdict": verdict, "reason": result.stop_reason}
        row["stage"] = "grading"
        started = time.monotonic()
        try:
            if sandbox:
                # Never grade the local input copy when a remote export is absent.
                artifacts = Path(result.export_path) if result.export_path else trial / "no-exports"
            else:
                artifacts = trial / "outputs"
                artifacts.mkdir()
                for name in case.outputs:
                    if (work / name).is_file():
                        shutil.copyfile(work / name, artifacts / name)
            row["artifacts"] = str(artifacts.relative_to(root)) if artifacts.is_dir() else None
            checks = await grade(
                case, result, artifacts, trial / "grader", sandbox, limits.grader_timeout
            )
            passed = bool(checks) and all(checks.values())
            row.update(
                checks=checks,
                verdict="pass" if passed else "fail",
                reason=None if passed else "assertion_failed",
            )
        finally:
            row["grading_ms"] = round((time.monotonic() - started) * 1000, 3)
    except asyncio.CancelledError:
        row.update(verdict="cancelled", reason="user_cancelled")
    except TimeoutError:
        row.update(
            verdict="fail" if row["stage"] == "run" else "error",
            reason="trial_timeout" if row["stage"] == "run" else "grader_timeout",
        )
    except Exception as error:
        # One broken grader or fixture must leave a journal entry and allow later trials to run.
        reason = error.code if isinstance(error, ToolError) else type(error).__name__
        row.update(reason=reason, detail=str(error))
    return row


async def experiment(
    output: Path,
    config: RunConfig,
    limits: Limits,
    *,
    provider: ModelProvider | None = None,
    sandbox: WorkspaceFactory | None = None,
    settings: Settings | None = None,
    environment_id: str | None = None,
) -> tuple[Path, dict]:
    if (provider is None) != (sandbox is None) or (sandbox and settings is None):
        raise ValueError("A live experiment requires both a provider and a sandbox")
    if min(limits.repeat, limits.trial_timeout, limits.grader_timeout) < 1:
        raise ValueError("Repeat and time limits must be positive")
    suite = load_cases()
    cases = [case for case in suite if not sandbox or case.category == "coding"]
    package = Path(__file__).resolve().parents[1]
    fixture_files = []
    for case in suite:
        fixture_files.append(case.directory / "case.json")
        fixture_files.extend(case.directory / "inputs" / name for name in case.inputs)
        if case.outputs:
            fixture_files.append(case.directory / "reference.txt")
    evaluator = Path(__file__).resolve().parent
    plan = {
        "experiment_id": uuid4().hex,
        "created_at": datetime.now(UTC).isoformat(),
        "suite": SUITE.name,
        "suite_hash": fingerprint(
            fixture_files + [evaluator / "grading.py", evaluator / "cases.py"], package
        ),
        "runtime_hash": fingerprint(
            [p for p in package.rglob("*.py") if evaluator not in p.parents], package
        ),
        "prompt_hash": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
        "profile": "deepseek-sandbox" if sandbox else "offline",
        "environment": (
            {"manager": settings.agent_env_url, "image": environment_id}
            if sandbox
            else {"python": platform.python_version(), "system": platform.system()}
        ),
        "provider": (
            {
                "base_url": settings.base_url,
                "thinking": settings.thinking,
                "context_window": settings.context_window,
            }
            if sandbox
            else {"scripted": True}
        ),
        "config": asdict(config),
        **asdict(limits),
        "cases": [
            {
                "id": c.id,
                "version": c.version,
                "category": c.category,
                "writable": c.writable,
                "inputs": c.inputs,
                "outputs": c.outputs,
            }
            for c in cases
        ],
    }
    root = output.resolve() / plan["experiment_id"]
    root.mkdir(mode=0o700, parents=True)
    write_json(root / "manifest.json", plan)
    print(f"Experiment: {root}", file=sys.stderr, flush=True)
    rows = []
    with (root / "trials.jsonl").open("x") as journal:
        for case in cases:
            for number in range(1, limits.repeat + 1):
                row = await run_trial(case, number, root, config, limits, provider, sandbox)
                journal.write(json.dumps(row, ensure_ascii=False) + "\n")
                journal.flush()
                rows.append(row)
                print(
                    f"{case.id} #{number}: {row['verdict']} {row['reason'] or ''}", file=sys.stderr
                )
                if row["verdict"] == "cancelled" or asyncio.current_task().cancelling():
                    break
            if rows[-1]["verdict"] == "cancelled" or asyncio.current_task().cancelling():
                break
    summary = report(plan, rows)
    write_json(root / "report.json", summary)
    return root, summary
