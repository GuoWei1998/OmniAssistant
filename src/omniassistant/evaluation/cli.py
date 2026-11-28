"""Command-line entry point for a fixed evaluation suite."""

import argparse
import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

from omniassistant.adapters.agent_env import AgentEnvWorkspace, http_base
from omniassistant.config import Settings
from omniassistant.models import RunConfig
from omniassistant.providers.deepseek import DeepSeekProvider

from .cases import SUITE
from .report import compare
from .runner import Limits, experiment


async def run(args) -> int:
    limits = Limits(args.repeat, args.trial_timeout, args.grader_timeout)
    if args.profile == "offline":
        if args.model or args.environment_id:
            raise ValueError("--model and --environment-id require the deepseek-sandbox profile")
        config = RunConfig(model="scripted", max_steps=args.max_steps)
        root, summary = await experiment(args.output, config, limits)
    else:
        settings = Settings.load(args.env_file)
        if not settings.agent_env_url:
            raise ValueError("Set OMNIASSISTANT_AGENT_ENV_URL for the deepseek-sandbox profile.")
        settings = replace(settings, agent_env_url=http_base(settings.agent_env_url))
        config = RunConfig(model=args.model or settings.model, max_steps=args.max_steps)

        def sandbox(path, events, inputs, outputs):
            return AgentEnvWorkspace(
                settings.agent_env_url,
                path,
                events,
                inputs,
                outputs,
                manager_token=settings.agent_env_token,
            )

        provider = DeepSeekProvider(
            settings.api_key,
            settings.base_url,
            thinking=settings.thinking,
            context_window=settings.context_window,
        )
        try:
            root, summary = await experiment(
                args.output,
                config,
                limits,
                provider=provider,
                sandbox=sandbox,
                settings=settings,
                environment_id=args.environment_id,
            )
        finally:
            await provider.aclose()
    if args.json:
        print(json.dumps({"experiment": str(root), **summary}, ensure_ascii=False, indent=2))
    else:
        for category, group in summary["by_category"].items():
            counts = group["counts"]
            print(
                f"{category}: {counts['pass']}/{group['attempted']} passed "
                f"({counts['fail']} failed, {counts['error']} errors, "
                f"{counts['cancelled']} cancelled)"
            )
        print(f"Report: {root / 'report.json'}")
    counts = summary["counts"]
    if counts["cancelled"]:
        return 130
    return int(bool(counts["error"] or counts["fail"]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate OmniAssistant on versioned coding tasks."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("run")
    start.add_argument("--suite", choices=[SUITE.name], default=SUITE.name)
    start.add_argument("--profile", choices=["offline", "deepseek-sandbox"], default="offline")
    start.add_argument("--repeat", type=int, default=1)
    start.add_argument("--max-steps", type=int, default=20)
    start.add_argument("--trial-timeout", type=int, default=300, metavar="SECONDS")
    start.add_argument("--grader-timeout", type=int, default=30, metavar="SECONDS")
    start.add_argument("--output", type=Path, default=Path(".omniassistant/evals"))
    start.add_argument("--env-file", default=".env")
    start.add_argument("--model")
    start.add_argument("--json", action="store_true", help="Print the full report as JSON")
    start.add_argument("--environment-id", help="Deployed Worker image version or digest")
    diff = commands.add_parser("compare")
    diff.add_argument("baseline", type=Path)
    diff.add_argument("candidate", type=Path)
    diff.add_argument("--json", action="store_true", help="Print full reports and paired deltas")
    args = parser.parse_args(argv)
    try:
        if args.command == "compare":
            result = compare(args.baseline, args.candidate)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                for key, (before, after) in result["changes"].items():
                    print(f"{key}: {before} -> {after}")
                for label in ("baseline", "candidate"):
                    summary = result[label]
                    print(
                        f"{label}: {summary['profile']}, {summary['counts']}, "
                        f"{summary['attempted']}/{summary['planned']} attempted"
                    )
                if not result["comparable"]:
                    print("Different suites or environments. See the individual reports.")
                for pair in result.get("pairs", []):
                    print(
                        f"{pair['case_id']} #{pair['trial']}: {pair['outcome']} "
                        f"{pair['verdicts']}  runs={pair['runs']}  delta={pair['delta']}"
                    )
            return 0
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130
    except (ValueError, KeyError, OSError) as error:
        print(f"Evaluation error: {error}", file=sys.stderr)
        return 1
