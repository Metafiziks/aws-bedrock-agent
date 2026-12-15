#!/usr/bin/env bash
# Build the two deployment directories that Terraform and CI zip:
#   terraform/lambda_build  Lambda, Python 3.12 x86_64 (rerank, anomaly scoring, telemetry)
#   terraform/agent_build   AgentCore Runtime, Python 3.13 arm64 (the agent)
# Wheels are fetched for the target platform, so this works from macOS or Linux.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LAMBDA_BUILD="${REPO_ROOT}/terraform/lambda_build"
AGENT_BUILD="${REPO_ROOT}/terraform/agent_build"

echo "► Building Lambda package (Linux x86_64 wheels)..."
rm -rf "${LAMBDA_BUILD}" && mkdir -p "${LAMBDA_BUILD}"
python3 -m pip install \
  --platform manylinux_2_28_x86_64 --platform manylinux2014_x86_64 \
  --target "${LAMBDA_BUILD}" \
  --implementation cp \
  --python-version 3.12 \
  --only-binary :all: \
  --no-cache-dir \
  --no-compile \
  -q \
  -r "${REPO_ROOT}/src/lambda/requirements.txt"
find "${LAMBDA_BUILD}" -type d \( -name tests -o -name test -o -name __pycache__ -o -name doc -o -name docs \) -prune -exec rm -rf {} +
find "${LAMBDA_BUILD}" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete
cp "${REPO_ROOT}"/src/lambda/{handler,iforest_scorer,cloudwatch_sink}.py "${LAMBDA_BUILD}/"
LAMBDA_BUILD_KB=$(du -sk "${LAMBDA_BUILD}" | cut -f1)
if (( LAMBDA_BUILD_KB >= 256000 )); then
  echo "ERROR: Lambda package unzipped size is ${LAMBDA_BUILD_KB} KiB; AWS limit is 250 MiB."
  exit 1
fi
echo "  ✓ Lambda package ready ($(du -sh "${LAMBDA_BUILD}" | cut -f1))"

echo "► Building agent package (Linux arm64 wheels)..."
rm -rf "${AGENT_BUILD}" && mkdir -p "${AGENT_BUILD}"
python3 -m pip install \
  --platform manylinux_2_28_aarch64 --platform manylinux2014_aarch64 \
  --target "${AGENT_BUILD}" \
  --implementation cp \
  --python-version 3.13 \
  --only-binary :all: \
  --no-cache-dir \
  --no-compile \
  -q \
  -r "${REPO_ROOT}/src/agent/requirements.txt"
find "${AGENT_BUILD}" -type d -name __pycache__ -prune -exec rm -rf {} +
cp "${REPO_ROOT}"/src/agent/{main,rag,memory}.py "${AGENT_BUILD}/"
echo "  ✓ Agent package ready ($(du -sh "${AGENT_BUILD}" | cut -f1))"
