"""Repository entry point: python -m evaluation.run swe-bench --output DIR."""

import argparse
import fcntl
import subprocess
import sys
from pathlib import Path

from .swe_bench import pipeline

DATASETS = {"swe-bench": pipeline}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run a dataset against a coding agent")
    commands = parser.add_subparsers(dest="dataset", required=True)
    for name, implementation in DATASETS.items():
        command = commands.add_parser(name)
        command.add_argument("--output", type=Path, required=True, help="Experiment directory")
        command.add_argument("--agent", type=Path, help="External agent executable")
        command.add_argument("--timeout", type=int, default=1800, help="Seconds per agent attempt")
        implementation.arguments(command)
    args = parser.parse_args(argv)
    if args.timeout < 1:
        parser.error("timeouts must be positive")
    args.output = args.output.resolve()
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with (args.output / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return DATASETS[args.dataset].run(args)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError, ImportError, subprocess.CalledProcessError) as error:
        print(f"Evaluation stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
