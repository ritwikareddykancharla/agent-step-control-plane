#!/usr/bin/env bash
# Re-run the benchmark subset against a real model on Amazon Bedrock.
# Credentials come from the environment (AWS_PROFILE or the usual AWS variables); nothing is hardcoded.
#   AWS_PROFILE=my-profile bench/run_bedrock.sh [--tasks 30] [--baseline-tasks 10] [--budget-usd 2.6]
set -euo pipefail
cd "$(dirname "$0")/.."
export AWS_REGION="${AWS_REGION:-us-west-2}"
export BEDROCK_MODEL_ID="${BEDROCK_MODEL_ID:-us.anthropic.claude-sonnet-4-6}"
if [[ -z "${AWS_PROFILE:-}" && -z "${AWS_ACCESS_KEY_ID:-}" ]]; then
  echo "Set AWS_PROFILE (or AWS access key variables) before running." >&2
  exit 1
fi
exec uv run --extra bedrock python -m bench.run_bedrock "$@"
