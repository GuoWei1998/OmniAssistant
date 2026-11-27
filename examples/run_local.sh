#!/usr/bin/env bash
# Run one coding task with local tool execution (v0.1 path).
# Tools read and write the workspace directory directly; commands run on
# this host. write_file and execute_command need interactive approval.
#
# Usage: bash examples/run_local.sh /path/to/workspace ["task text"]
set -euo pipefail
cd "$(dirname "$0")/.."

workspace=${1:?usage: bash examples/run_local.sh <workspace-dir> [task]}
task=${2:-"读取 README.md，说明项目的入口和目录结构"}

uv run omniassistant \
  --workspace "$workspace" \
  --execution local \
  "$task"
