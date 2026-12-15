#!/usr/bin/env bash
set -euo pipefail

# Protected mode (KB_ACCESS_MODE=protected): document-level access control, see guides/protected-mode.md
if [ "${KB_ACCESS_MODE:-sample}" = "protected" ]; then
  exec bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/teardown_protected.sh"
fi

ENV_NAME="${ENV_NAME:-search-agent}"
REGION="${REGION:-us-east-1}"
ENABLE_AGENT_MEMORY="${ENABLE_AGENT_MEMORY:-false}"
MEMORY_RETENTION_DAYS="${MEMORY_RETENTION_DAYS:-30}"
MEMORY_DEFAULT_ID_MODE="${MEMORY_DEFAULT_ID_MODE:-explicit}"

echo ""
echo "=== Teardown: Removing all resources ==="
echo ""
read -r -p "  ⚠️  This will delete all resources for ENV_NAME='${ENV_NAME}'. Press Enter to continue or Ctrl+C to cancel..."
echo ""

command -v aws >/dev/null || { echo "ERROR: aws CLI not found. Install from https://aws.amazon.com/cli/"; exit 1; }
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)

TF_VARS="-var=region=${REGION} -var=env_name=${ENV_NAME} -var=account_id=${ACCOUNT_ID} -var=enable_agent_memory=${ENABLE_AGENT_MEMORY} -var=memory_retention_days=${MEMORY_RETENTION_DAYS} -var=memory_default_id_mode=${MEMORY_DEFAULT_ID_MODE}"
[[ -n "${GITHUB_REPO:-}" ]] && TF_VARS="${TF_VARS} -var=github_repo=${GITHUB_REPO}"
[[ -n "${ALERT_EMAIL:-}" ]] && TF_VARS="${TF_VARS} -var=alert_email=${ALERT_EMAIL}"

terraform -chdir=terraform init -input=false >/dev/null
# Read before destroy: AgentCore creates the runtime's log groups itself, outside Terraform
AGENT_RUNTIME_ID=$(terraform -chdir=terraform output -raw agent_runtime_id 2>/dev/null || true)

# Terraform reads the package directories even to destroy; a clean checkout has none
for dir in terraform/lambda_build terraform/agent_build; do
  [[ -d "$dir" ]] || { mkdir -p "$dir" && touch "$dir/placeholder"; }
done

echo "► Destroying infrastructure with Terraform..."
terraform -chdir=terraform destroy -auto-approve ${TF_VARS}
echo "  ✓ Infrastructure destroyed"
echo ""

if [[ "${AGENT_RUNTIME_ID}" =~ ^[A-Za-z][A-Za-z0-9_]*-[A-Za-z0-9]{10}$ ]]; then
  echo "► Deleting AgentCore Runtime log groups..."
  PREFIX="/aws/bedrock-agentcore/runtimes/${AGENT_RUNTIME_ID}-"
  for group in $(aws logs describe-log-groups --region "${REGION}" \
      --log-group-name-prefix "${PREFIX}" --query "logGroups[].logGroupName" --output text); do
    aws logs delete-log-group --region "${REGION}" --log-group-name "${group}"
    echo "  ✓ Deleted ${group}"
  done
  echo ""
fi

echo "=== Teardown Complete ==="
echo ""
