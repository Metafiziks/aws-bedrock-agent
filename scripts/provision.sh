#!/usr/bin/env bash
set -euo pipefail

# Protected mode (KB_ACCESS_MODE=protected): document-level access control, see guides/protected-mode.md
if [ "${KB_ACCESS_MODE:-sample}" = "protected" ]; then
  exec bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/provision_protected.sh"
fi

ENV_NAME="${ENV_NAME:-search-agent}"
REGION="${REGION:-us-east-1}"
ENABLE_AGENT_MEMORY="${ENABLE_AGENT_MEMORY:-false}"
MEMORY_RETENTION_DAYS="${MEMORY_RETENTION_DAYS:-30}"
MEMORY_DEFAULT_ID_MODE="${MEMORY_DEFAULT_ID_MODE:-explicit}"

echo ""
echo "=== Provision: Infrastructure + Knowledge Base Setup ==="
echo ""

# --- Prerequisite check ---
echo "► Checking prerequisites..."
command -v aws       >/dev/null || { echo "ERROR: aws CLI not found. Install from https://aws.amazon.com/cli/"; exit 1; }
command -v terraform >/dev/null || { echo "ERROR: terraform not found. brew install hashicorp/tap/terraform"; exit 1; }
command -v python3   >/dev/null || { echo "ERROR: python3 not found."; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' \
  || { echo "ERROR: Python 3.12 or newer is required (python3 is $(python3 --version))."; exit 1; }
aws sts get-caller-identity --query Account --output text >/dev/null \
  || { echo "ERROR: Not authenticated. Run: aws configure sso OR aws configure"; exit 1; }

echo ""
echo "┌─────────────────────────────────────────────────────────────────┐"
echo ""

ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
TF_VARS="-var=region=${REGION} -var=env_name=${ENV_NAME} -var=account_id=${ACCOUNT_ID} -var=enable_agent_memory=${ENABLE_AGENT_MEMORY} -var=memory_retention_days=${MEMORY_RETENTION_DAYS} -var=memory_default_id_mode=${MEMORY_DEFAULT_ID_MODE}"
# Passed only when set, so terraform.tfvars is not overridden. github_repo grants that
# repository's Actions a role in this account: never default it to someone else's.
[[ -n "${GITHUB_REPO:-}" ]] && TF_VARS="${TF_VARS} -var=github_repo=${GITHUB_REPO}"
[[ -n "${ALERT_EMAIL:-}" ]] && TF_VARS="${TF_VARS} -var=alert_email=${ALERT_EMAIL}"

# --- Purge stale non-count Firehose state entries (pre-conditional-refactor) ---
terraform -chdir=terraform init -upgrade -input=false -reconfigure -no-color >/dev/null 2>&1 || true
for r in aws_iam_role.firehose aws_iam_role.cwl_subscription aws_iam_role_policy.firehose_s3 aws_iam_role_policy.cwl_subscription_firehose aws_kinesis_firehose_delivery_stream.telemetry aws_cloudwatch_log_subscription_filter.telemetry; do
  terraform -chdir=terraform state rm "$r" 2>/dev/null || true
done

# --- Stage 1: Create OpenSearch collection + IAM (no KB yet) ---
echo "► Stage 1: Provisioning OpenSearch collection and IAM..."
terraform -chdir=terraform init -upgrade -input=false -reconfigure
terraform -chdir=terraform apply -auto-approve -input=false ${TF_VARS} \
  -target=aws_opensearchserverless_security_policy.encryption \
  -target=aws_opensearchserverless_security_policy.network \
  -target=aws_opensearchserverless_access_policy.kb \
  -target=aws_opensearchserverless_collection.kb \
  -target=aws_iam_role.kb \
  -target=aws_iam_role_policy.kb_s3 \
  -target=time_sleep.wait_for_collection
echo "  ✓ OpenSearch collection ready"
echo ""

# --- Create the k-NN vector index (Bedrock requires it to pre-exist) ---
echo "► Creating OpenSearch k-NN index..."
COLLECTION_ENDPOINT=$(terraform -chdir=terraform output -raw collection_endpoint)
# Use a venv to avoid Homebrew's externally-managed-environment restriction
python3 -m venv /tmp/aoss-venv --clear 2>/dev/null || true
/tmp/aoss-venv/bin/pip install boto3 requests opensearch-py requests-aws4auth -q
COLLECTION_ENDPOINT="${COLLECTION_ENDPOINT}" AWS_REGION="${REGION}" \
  /tmp/aoss-venv/bin/python3 scripts/create_os_index.py
echo ""

# --- Build the Lambda and agent deployment packages ---
bash scripts/build_packages.sh
echo ""

# --- Stage 2: Full apply (KB, Agent, Lambda, etc.) ---
echo "► Stage 2: Provisioning Knowledge Base, AgentCore Runtime, and Lambda..."
terraform -chdir=terraform apply -auto-approve -input=false ${TF_VARS}
echo "  ✓ Infrastructure ready"
echo "  Memory enabled: ${ENABLE_AGENT_MEMORY} (retention=${MEMORY_RETENTION_DAYS}d, default_id_mode=${MEMORY_DEFAULT_ID_MODE})"
echo ""

BUCKET=$(terraform -chdir=terraform output -raw docs_bucket)
KB_ID=$(terraform -chdir=terraform output -raw knowledge_base_id)
DS_ID=$(terraform -chdir=terraform output -raw data_source_id)

# --- Upload documents to S3 ---
echo "► Uploading documents to S3..."
aws s3 sync docs/ "s3://${BUCKET}/docs/" --region "${REGION}"
echo "  ✓ Documents uploaded"
echo ""

# --- Trigger Knowledge Base sync ---
echo "► Syncing Knowledge Base (indexing documents)..."
JOB=$(aws bedrock-agent start-ingestion-job \
  --knowledge-base-id "${KB_ID}" \
  --data-source-id "${DS_ID}" \
  --region "${REGION}" \
  --query "ingestionJob.ingestionJobId" --output text)

echo "  Ingestion job: ${JOB}"
echo "  Waiting for completion..."
while true; do
  STATUS=$(aws bedrock-agent get-ingestion-job \
    --knowledge-base-id "${KB_ID}" \
    --data-source-id "${DS_ID}" \
    --ingestion-job-id "${JOB}" \
    --region "${REGION}" \
    --query "ingestionJob.status" --output text)
  echo "  Status: ${STATUS}"
  [[ "$STATUS" == "COMPLETE" ]] && break
  [[ "$STATUS" == "FAILED" ]]   && { echo "ERROR: Ingestion failed"; exit 1; }
  sleep 10
done
# COMPLETE means written, not yet searchable: OpenSearch Serverless refreshes behind it,
# and evals run too early retrieve only some of the documents.
echo "  Waiting 90s for the index to become searchable..."
sleep 90
echo "  ✓ Knowledge Base indexed"
echo ""

LAMBDA_URL=$(terraform -chdir=terraform output -raw lambda_url)
AGENT_RUNTIME_ID=$(terraform -chdir=terraform output -raw agent_runtime_id)

echo "=== Provision Complete ==="
echo "  Bucket        : s3://${BUCKET}"
echo "  Knowledge Base : ${KB_ID}"
echo "  Agent runtime : ${AGENT_RUNTIME_ID}"
echo "  Lambda URL    : ${LAMBDA_URL}"
echo ""
echo "► Test your agent:"
echo "  curl -X POST ${LAMBDA_URL} \\"
echo "    -H 'Content-Type: application/json' \\"
echo "    -d '{\"message\": \"What documents are available?\"}'"
echo ""

echo "► Generating eval cases from docs/..."
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="/tmp/aoss-venv"
"${VENV_DIR}/bin/pip" install boto3 -q
AWS_REGION="${REGION}" \
  "${VENV_DIR}/bin/python3" "${SCRIPT_DIR}/generate_eval_cases.py"
echo ""

echo "► Running automated evaluations..."
echo ""

# Ensure eval dependencies are present in the venv
"${VENV_DIR}/bin/pip" install requests boto3 -q

# A failed quality gate is reported at the end; it must not skip the rest of the setup
EVAL_STATUS=0
LAMBDA_URL="${LAMBDA_URL}" \
AWS_REGION="${REGION}" \
MEMORY_EVAL_ENABLED="${ENABLE_AGENT_MEMORY}" \
"${VENV_DIR}/bin/python3" "${SCRIPT_DIR}/run_evals.py" \
  --output "${SCRIPT_DIR}/../eval_results.json" || EVAL_STATUS=$?
echo ""

# --- Bootstrap IsolationForest with 5× eval baseline runs ---
S3_MODEL_BUCKET=$(terraform -chdir=terraform output -raw s3_model_bucket)
S3_TELEMETRY_PREFIX=$(terraform -chdir=terraform output -raw s3_telemetry_prefix)

echo "► Collecting baseline telemetry (5 eval runs → IsolationForest training)..."
for BASELINE_RUN in 1 2 3 4 5; do
  echo "  Baseline run ${BASELINE_RUN}/5..."
  LAMBDA_URL="${LAMBDA_URL}" \
  AWS_REGION="${REGION}" \
  EVAL_IS_BASELINE=true \
  MEMORY_EVAL_ENABLED=false \
  S3_MODEL_BUCKET="${S3_MODEL_BUCKET}" \
  SKIP_HHEM=true \
    "${VENV_DIR}/bin/python3" "${SCRIPT_DIR}/run_evals.py" --no-judge \
      --output "/tmp/baseline_run_${BASELINE_RUN}.json" 2>/dev/null || true
done
echo "  ✓ Baseline telemetry written to s3://${S3_MODEL_BUCKET}/${S3_TELEMETRY_PREFIX}"
echo ""

# Train IsolationForest on baseline telemetry
echo "► Training IsolationForest anomaly model..."
# Same scikit-learn as the Lambda, which unpickles this model
"${VENV_DIR}/bin/pip" install -r "${SCRIPT_DIR}/../src/lambda/requirements.txt" -q
S3_MODEL_BUCKET="${S3_MODEL_BUCKET}" \
S3_MODEL_KEY="models/iforest.pkl" \
S3_TELEMETRY_PREFIX="${S3_TELEMETRY_PREFIX}" \
AWS_REGION="${REGION}" \
MIN_BASELINE_ROWS=10 \
  "${VENV_DIR}/bin/python3" "${SCRIPT_DIR}/../observability/train_baseline.py" || \
  echo "  ⚠ IForest training deferred — Firehose may not have flushed yet (retries weekly)"
echo ""

# Set GitHub Actions repo variables so CI workflows work without manual config
if command -v gh &>/dev/null && gh auth status &>/dev/null 2>&1; then
  echo "► Setting GitHub Actions repo variables..."
  ROLE_ARN=$(terraform -chdir=terraform output -raw github_actions_role_arn)
  KB_ID_OUT=$(terraform -chdir=terraform output -raw knowledge_base_id)
  DS_ID_OUT=$(terraform -chdir=terraform output -raw data_source_id)

  gh secret set AWS_ROLE_ARN        --body "${ROLE_ARN}"
  gh secret set DOCS_BUCKET         --body "${BUCKET}"
  gh secret set KNOWLEDGE_BASE_ID   --body "${KB_ID_OUT}"
  gh secret set DATA_SOURCE_ID      --body "${DS_ID_OUT}"
  gh variable set AWS_REGION        --body "${REGION}"
  gh variable set ENV_NAME          --body "${ENV_NAME}"
  gh variable set AGENT_RUNTIME_ID  --body "${AGENT_RUNTIME_ID}"
  gh variable set LAMBDA_URL        --body "${LAMBDA_URL}"
  echo "  ✓ Repo secrets and variables set"
  echo ""
  echo "► To activate GitHub Actions workflows, copy them to .github/workflows/:"
  echo "  cp workflows/*.yml .github/workflows/"
  echo "  git add .github/workflows/ && git commit -m 'Activate CI workflows' && git push"
else
  echo "► Skipping GitHub Actions variable setup (gh CLI not authenticated)"
  echo "  To wire up CI manually, run:"
  echo "    gh secret set AWS_ROLE_ARN        --body \"\$(terraform -chdir=terraform output -raw github_actions_role_arn)\""
  echo "    gh secret set DOCS_BUCKET         --body \"${BUCKET}\""
  echo "    gh secret set KNOWLEDGE_BASE_ID   --body \"\$(terraform -chdir=terraform output -raw knowledge_base_id)\""
  echo "    gh secret set DATA_SOURCE_ID      --body \"\$(terraform -chdir=terraform output -raw data_source_id)\""
  echo "    gh variable set AWS_REGION        --body \"${REGION}\""
  echo "    gh variable set ENV_NAME          --body \"${ENV_NAME}\""
  echo "    gh variable set AGENT_RUNTIME_ID  --body \"${AGENT_RUNTIME_ID}\""
  echo "    gh variable set LAMBDA_URL        --body \"${LAMBDA_URL}\""
fi
echo ""

if [[ "${EVAL_STATUS}" -ne 0 ]]; then
  echo "✗ Provisioned, but the evaluation gate failed. See eval_results.json." >&2
  exit "${EVAL_STATUS}"
fi
