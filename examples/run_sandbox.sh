#!/usr/bin/env bash
# Run one coding task inside an agent-env sandbox (v0.2 path).
# The same tools talk to a remote workspace through the agent-env manager
# and worker. Prerequisites:
#   1. A manager is reachable (set OMNIASSISTANT_AGENT_ENV_URL or --agent-env-url);
#   2. The worker address returned by the manager is reachable from this
#      machine (docker backend: run on the manager host; kube backend: same
#      VPC as the cluster or Pod network routing).
# --upload/--export move files between the local workspace and the sandbox.
#
# Usage: bash examples/run_sandbox.sh /path/to/workspace ["task text"]
set -euo pipefail
cd "$(dirname "$0")/.."

workspace=${1:?usage: bash examples/run_sandbox.sh <workspace-dir> [task]}
task=${2:-"定位并修复失败的测试，然后运行相关测试并报告"}
manager=${OMNIASSISTANT_AGENT_ENV_URL:-http://127.0.0.1:8080}

uv run omniassistant \
  --workspace "$workspace" \
  --execution sandbox \
  --agent-env-url "$manager" \
  "$task"
