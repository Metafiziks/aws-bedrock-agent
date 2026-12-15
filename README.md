# aws-bedrock-agent

A Terraform template that deploys a **RAG agent on Amazon Bedrock AgentCore**, backed by your own document corpus in **Bedrock Knowledge Bases**. Ask questions in natural language: the agent answers from retrieved passages and cites source files with direct S3 links. Includes optional **AgentCore Memory** session summaries, an **automated evaluation suite** that scores a deployment on faithfulness, answer relevance, citation accuracy, latency and memory recall, and an **ML observability layer** with Bedrock Rerank, IsolationForest anomaly detection and HHEM hallucination scoring.

> It no longer uses Bedrock Agents Classic, which AWS
> [closed to accounts without prior usage](https://docs.aws.amazon.com/bedrock/latest/userguide/agents-classic-maintenance-mode.html)
> on July 30, 2026. The AgentCore version has been deployed and tested once on a real AWS account; see
> [Verification status](#verification-status) for what that did and did not cover.

```bash
$ curl -X POST https://<lambda-url> \
    -H 'Content-Type: application/json' \
    -d '{"message": "What should I do if a hydraulic press is leaking oil?"}'

{
  "answer": "If a hydraulic press is leaking oil, immediately stop the machine and notify
  maintenance personnel. Do not operate the press while there are active hydraulic leaks.
  Use absorbent pads and follow established spill response procedures.
  - [hydraulic_press_troubleshooting.txt](https://...s3.amazonaws.com/docs/maintenance/hydraulic_press_troubleshooting.txt)",
  "sessionId": "abc-123"
}
```

## Verification status

One live test on December 14, 2026 (us-east-1, memory enabled, an account with earlier Bedrock use, administrator
credentials), followed by teardown.

**Final eval run, 12 document cases and 1 memory case, starting from a cold Lambda:**

| Metric | Result | Threshold |
|---|---:|---:|
| Faithfulness (Nova Pro judge) | 0.88 | ≥ 0.70 |
| Answer relevance | 0.98 | ≥ 0.75 |
| Citation recall | 1.00 | ≥ 0.60 |
| Keyword recall | 0.88 | ≥ 0.65 |
| p95 latency | 4955 ms | ≤ 8000 ms |

Read these as a smoke test on six short documents. The questions are generated from those documents, and the
judge sees only the cited file names, not their text, so its faithfulness score is weak evidence.
HHEM was not measured.

The latency pass is narrow. The slowest of the 17 requests was the cold one at 8118 ms, over the limit; this
p95 calculation leaves it out. Two earlier runs that day failed the gate (8397 and 8161 ms). The second of those
figures was the memory case's requests added together, which the eval now counts one by one.

**Also observed live:**

- 7 of 7 questions the documents cannot answer returned the "not found" message with no citations
- Memory recalled a preference in a new session
- Cohere Rerank returned scores, and the anomaly model trained on 55 eval rows and scored requests in Lambda
- The first request to a new Lambda instance and session took about 8.7s; a warm Lambda with a new session about 3.5s
- `docs/` was publicly readable; the model, code package and telemetry prefixes returned 403
- The code update steps the CI deploy job runs worked (with administrator credentials, not the CI role)
- Teardown destroyed all 31 resources and left the account as it was found

**Not verified:**

- **A from-scratch deployment of the final code.** Fixes found during testing were applied to the running
  stack. In particular, the wait for the search index to fill has not been exercised on an empty index
- A brand-new AWS account, a region other than us-east-1, or deploying with a least-privilege IAM principal
- The GitHub Actions workflows themselves, including the CI role's permissions
- Deploying with memory disabled, or with `enable_firehose=true` (the disabled-memory case is only planned
  against mocked providers)
- Load, concurrency and actual cost
- Protected mode, whose code this port did not change. Its one live run (see below) predates the port

Offline, the unit tests, `terraform validate` and a plan against mocked providers
(`terraform -chdir=terraform test`) run without an AWS account.

## What it deploys

| Resource | Purpose |
|---|---|
| S3 Bucket | Stores the document corpus (`docs/` is public-read for citation links), code packages, model and telemetry |
| Bedrock Knowledge Base | RAG — chunks, embeds, and indexes documents; retrieves relevant passages |
| OpenSearch Serverless | Vector store (k-NN index, 1024-dim) backing the Knowledge Base |
| AgentCore Runtime | Runs the agent in `src/agent` ([Strands Agents](https://strandsagents.com) + Amazon Nova Lite), deployed as a code package, no container |
| AgentCore Memory (optional) | Session summaries scoped by `memoryId` for user preferences and conversation continuity |
| Lambda Function + URL | Public HTTP endpoint for invoking the agent |
| AWS Budgets | Monthly cost alert at $50 |
| GitHub OIDC | Secretless GitHub Actions auth |

## Architecture

```
User question (HTTP POST to Lambda URL)
     │
     ▼
Lambda (handler.py): validates input, reranks, scores anomalies, logs telemetry
     │  bedrock-agentcore:InvokeAgentRuntime   (one Runtime session per sessionId + memoryId)
     ▼
AgentCore Runtime (src/agent)
     │  ├─ optional: recall session summaries from AgentCore Memory, save each turn
     │  ├─ bedrock:Retrieve on the question, before the model is called
     │  └─ Strands agent (Nova Lite) may search again, marks passages it used as [n]
     ▼
Bedrock Knowledge Base
     │  Titan Embed Text v2 (1024-dim) → OpenSearch Serverless
     │  indexed from
     ▼
S3 Bucket  (docs/ prefix · public read · HTTPS citation links)
```

### Why a code-defined agent and not the AgentCore managed harness

AWS recommends the [managed harness](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness.html)
as the closest match to Agents Classic unless you need to own the loop. This template does: it builds
citation links from the retrieved passages, and the reranker and anomaly detector need those passages and
their scores on every request.

### How citations work

The model marks the passages it used as `[n]`; the agent replaces the markers with links built from the
retrieval results, so a link can never come from model output. An answer with no markers carries no sources,
and a refusal, however the model words it, is returned as the standard "not found" message.

## Prerequisites

- [AWS CLI v2](https://aws.amazon.com/cli/) — `brew install awscli`
- [Terraform](https://developer.hashicorp.com/terraform/install) ≥ 1.5 (≥ 1.7 for `terraform test`) — `brew install hashicorp/tap/terraform`
- Python 3.12 or newer
- AWS account authenticated: `aws configure sso` or `aws configure`, in a region with AgentCore

**Cost:** the OpenSearch Serverless collection bills by the hour even when idle, and AWS applies a
[minimum capacity](https://aws.amazon.com/opensearch-service/pricing/) to it. Expect this to run to
hundreds of US dollars a month if left up, far above the $50 budget alert. Run teardown after testing.
AgentCore and Bedrock are billed by usage.

## Quick start

```bash
git clone https://github.com/Metafiziks/aws-bedrock-agent
cd aws-bedrock-agent

# 1. Authenticate
aws configure sso   # or: aws configure

# 2. Fill in your values (gitignored — never committed)
cat > terraform/terraform.tfvars <<EOF
account_id  = "$(aws sts get-caller-identity --query Account --output text)"
github_repo = "your-org/your-repo"
alert_email = "you@example.com"
region      = "us-east-1"
env_name    = "search-agent"   # 25 characters at most

# Optional AgentCore Memory
enable_agent_memory   = false
memory_retention_days = 30
memory_default_id_mode = "explicit"
EOF

# 3. Drop your .txt documents into docs/
#    (sample manufacturing docs already included)

# 4. Provision everything (~10-15 min)
bash scripts/provision.sh
```

The script will output the Lambda URL to test with:

```bash
curl -X POST https://<lambda-url> \
  -H 'Content-Type: application/json' \
  -d '{"message": "What documents are available?"}'
```

## Teardown

```bash
bash scripts/teardown.sh
```

Runs `terraform destroy`, then deletes the CloudWatch log groups that AgentCore Runtime creates on its own.

## Adding your documents

Drop `.txt` files into `docs/` before running `provision.sh`. Subdirectory structure is preserved as the S3 key prefix:

```
docs/
  safety/       lockout_tagout.txt
  maintenance/  hydraulic_press_guide.txt
  quality/      inspection_standard.txt
```

Re-run `bash scripts/provision.sh` to sync new docs and re-index.

## Memory layer

Memory is optional and disabled by default. When enabled, Terraform creates an AgentCore Memory with a
session-summary strategy. The agent saves each question and answer as an event, AgentCore summarizes them
in the background, and on later requests the agent searches that `memoryId`'s summaries.

RAG and memory stay separate by design:

| Layer | Use it for | Do not use it for |
|---|---|---|
| Knowledge Base / RAG | Manufacturing procedures, safety requirements, quality standards, troubleshooting facts, cited answers | User preferences or cross-session conversation continuity |
| Agent memory | User/session preferences, prior conversation context, summaries under the same `memoryId` | Source-of-truth procedure answers or uncited manufacturing facts |

Turns within one `sessionId` are remembered with or without this option: they are held in the session's
Runtime microVM and lost after 10 minutes idle, the same window as the Classic template.

### Differences from Agents Classic memory

| Classic | Now |
|---|---|
| `endSession: true` triggered the summary | No trigger exists or is needed; summaries are produced automatically. `endSession` only clears the in-session conversation |
| `storage_days` deleted summaries (1-365) | `memory_retention_days` (7-365) expires raw events. Summaries are **not** deleted by age; the agent ignores older ones, and teardown deletes the memory |
| Summaries loaded by Bedrock | The agent retrieves the 5 most relevant summaries for each question |
| Existing Classic summaries | Not migrated |

`memoryId` is not authentication: anyone who can call the public Lambda URL and knows a `memoryId` can read
what it remembers, as with the Classic template. Put your own sign-in in front before storing anything private.

### Configuration

Terraform variables:

| Variable | Default | Description |
|---|---:|---|
| `enable_agent_memory` | `false` | Creates AgentCore Memory with a session-summary strategy. |
| `memory_retention_days` | `30` | 7-365 days. See the table above. |
| `memory_default_id_mode` | `explicit` | Controls Lambda behavior when a request omits `memoryId`: `explicit` uses only a supplied `memoryId`; `user` derives `user:<userId>`; `session` derives `session:<sessionId>`. |

The provision script accepts the same values as environment variables:

```bash
ENABLE_AGENT_MEMORY=true \
MEMORY_RETENTION_DAYS=30 \
MEMORY_DEFAULT_ID_MODE=explicit \
bash scripts/provision.sh
```

### Request contract

```bash
curl -X POST https://<lambda-url> \
  -H 'Content-Type: application/json' \
  -d '{
    "message": "For future reference, my preferred handoff format is a short safety-first bullet list.",
    "sessionId": "session-001",
    "memoryId": "user-123"
  }'
```

Use the same `memoryId` on a later session to recall user-specific context:

```bash
curl -X POST https://<lambda-url> \
  -H 'Content-Type: application/json' \
  -d '{
    "message": "What handoff format should you use for me?",
    "sessionId": "session-002",
    "memoryId": "user-123"
  }'
```

Summaries are asynchronous, so the memory eval waits and retries recall.

### Memory eval

`tests/memory_eval_cases.json` includes `memory-shift-handoff-preference`. It is loaded in addition to generated document eval cases, so `scripts/generate_eval_cases.py` can overwrite `tests/eval_cases.json` without dropping memory coverage. Memory cases are skipped by default so existing RAG-only evals remain stable. Enable them for memory deployments:

```bash
MEMORY_EVAL_ENABLED=true bash scripts/eval.sh
```

## Moving from the Bedrock Agents Classic version

Tear the old deployment down **from the commit you deployed it with**, then provision from this one. An
in-place `terraform apply` is not supported.

| Agents Classic | This template |
|---|---|
| `aws_bedrockagent_agent`, `InvokeAgent` | AgentCore Runtime, `InvokeAgentRuntime` |
| Knowledge base association | `bedrock:Retrieve` from the agent code; the Knowledge Base is unchanged |
| Agent instruction | System prompt in `src/agent/rag.py` |
| Agent alias `live` | The Runtime's `DEFAULT` endpoint, which always serves the newest version |
| Session-summary memory | AgentCore Memory (see differences above) |
| Agent trace in the console | **Not replaced.** OpenTelemetry tracing is not set up; you have CloudWatch logs and the telemetry below |

The HTTP request and response are compatible; responses add `retrieval`.

Versions before this one left a Lambda log group behind after teardown. If you deployed with the same
`env_name`, delete `/aws/lambda/<env_name>-invoke` before provisioning.

## Protected mode (per-user document access)

Set `KB_ACCESS_MODE=protected` to answer only from documents the **signed-in user** may read, using
[Bedrock Managed Knowledge Base ACLs](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-acl.html).
Default behavior is unchanged. This mode has its own private bucket, knowledge base, Cognito user pool and
Terraform state (`terraform/protected`), never ingests the sample `docs/`, keeps no memory or conversations, and
returns source filenames, not public URLs.

```mermaid
flowchart LR
    U([User]) -->|"Cognito ID token"| G["API Gateway<br/>JWT authorizer"]
    G -->|"validated claims"| L["Lambda<br/>(no S3 access)"]
    L -->|"Retrieve + userContext = email claim"| K[("Managed Knowledge Base<br/>ACL-enabled S3 source")]
    K -->|"only documents the user may read"| L
    L -->|"excerpts only"| M["Nova (no tools)"]
    P["KB resource policy"] -.->|"denies Retrieve to all but the Lambda role"| K
```

```bash
export KB_ACCESS_MODE=protected
bash scripts/provision.sh && bash scripts/deploy.sh   # then scripts/ingest_protected.py, scripts/test_protected_live.py
bash scripts/teardown.sh                              # verifies nothing is left
```

**What it does not prove:** AWS does not authenticate the user inside the retrieval call. Bedrock filters by the email
it is given, so the JWT authorizer, the function and the KB resource policy provide that binding. It is not file
encryption, ACL changes apply after a sync (AWS: "a few minutes"; one tiny live test saw it enforced as soon as the sync completed), matching is by exact email
(users only, no groups), and the acceptance gate mints test tokens rather than testing your app's sign-in. One live run passed (and the account root user is not restricted by the KB policy). See [guides/protected-mode.md](guides/protected-mode.md).

## GitHub Actions CI/CD

Set `GITHUB_REPO=owner/repo` (or `github_repo` in `terraform.tfvars`) to create an OIDC role that only that
repository can assume. `provision.sh` then sets the secrets and variables if `gh` is authenticated. To set
them manually:

```bash
gh secret set AWS_ROLE_ARN        --body "$(terraform -chdir=terraform output -raw github_actions_role_arn)"
gh secret set DOCS_BUCKET         --body "$(terraform -chdir=terraform output -raw docs_bucket)"
gh secret set KNOWLEDGE_BASE_ID   --body "$(terraform -chdir=terraform output -raw knowledge_base_id)"
gh secret set DATA_SOURCE_ID      --body "$(terraform -chdir=terraform output -raw data_source_id)"
gh variable set AWS_REGION        --body "us-east-1"
gh variable set ENV_NAME          --body "search-agent"
gh variable set AGENT_RUNTIME_ID  --body "$(terraform -chdir=terraform output -raw agent_runtime_id)"
gh variable set LAMBDA_URL        --body "$(terraform -chdir=terraform output -raw lambda_url)"
```

| Workflow | Trigger | What it does |
|---|---|---|
| `.github/workflows/test.yml` | Push to `main`, pull requests | Unit tests, `terraform fmt`, `validate` and the mocked plan. No AWS account |
| `.github/workflows/deploy.yml` | Push to `main` | Syncs `docs/`, re-indexes, updates the agent and Lambda code. Skipped until `AGENT_RUNTIME_ID` is set |
| `.github/workflows/retrain-observability.yml` | Weekly | Retrains the anomaly model from telemetry in S3 |
| `workflows/run-evals.yml` | Push to `src/` or `tests/`, weekly | Runs the eval suite with the Nova Pro judge. Copy into `.github/workflows/` to activate |

No AWS access keys are stored; auth is OIDC.

To run the offline tests locally:

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r tests/requirements.txt
```

```bash
.venv/bin/python -m unittest discover -s tests
```

## Running Evaluations Locally

After provisioning:

```bash
bash scripts/eval.sh
```

`eval.sh` resolves the Lambda URL from terraform output automatically. To skip the LLM judge (faster, deterministic metrics only):

```bash
bash scripts/eval.sh --no-judge
```

Results are written to `eval_results.json`. Metrics scored:

| Metric | Method | Pass threshold |
|---|---|---|
| Keyword Recall | Deterministic | ≥ 0.65 |
| Citation Recall | Deterministic | ≥ 0.60 |
| p95 Latency | Deterministic | ≤ 8000ms |
| Faithfulness | Nova Pro judge | ≥ 0.70 |
| Answer Relevance | Nova Pro judge | ≥ 0.75 |

**Keeping evals in sync with your docs:**

When you change files in `docs/`, regenerate the eval cases before re-running:

```bash
AWS_REGION=us-east-1 python3 scripts/generate_eval_cases.py
bash scripts/eval.sh
```

`generate_eval_cases.py` reads every `.txt` file under `docs/`, calls Nova Pro to generate 2 Q&A test cases per document, and writes `tests/eval_cases.json`. Running `bash scripts/provision.sh` does this automatically after each doc sync.

## Comparison across cloud providers

|  | AWS (this repo) | [GCP](https://github.com/Metafiziks/gcp-search-agent) | [Azure](https://github.com/Metafiziks/azd-foundry-search-agent) |
|---|---|---|---|
| Provision | `bash scripts/provision.sh` | `bash scripts/provision.sh` | `azd up` |
| LLM | Amazon Nova Lite (Bedrock) | Gemini 3.5 Flash (Vertex AI) | GPT-5 (Azure AI Foundry) |
| Agent runtime | Bedrock AgentCore Runtime + Strands Agents | Google ADK + Cloud Run | Foundry hosted agent |
| RAG | Bedrock Knowledge Bases | Vertex AI Search Enterprise | Azure AI Search |
| Vector store | OpenSearch Serverless | Vertex AI Search (built-in) | Azure AI Search (built-in) |
| CI auth | GitHub OIDC | Workload Identity Federation | Azure OIDC (federated credentials) |
| Eval judge | Amazon Nova Pro | Gemini 3.5 Flash | GPT-5 |
| Memory | AgentCore Memory session summaries (optional) | ADK session/user state; optional Agent Engine Memory Bank path | Foundry Memory Store (preview) |
| Protected mode | `KB_ACCESS_MODE=protected` | `KB_ACCESS_MODE=protected` (Preview) | `KB_ACCESS_MODE=purview` (preview) |
| Protection mechanism | Managed Knowledge Base document ACLs (user emails) | Agent Search document ACLs | Purview sensitivity labels via Foundry IQ |
| Who proves the user | Your backend: API Gateway JWT authorizer (Cognito). Bedrock trusts the email it is given | The user's own Google token, checked by Agent Search | The user's delegated token, checked by Azure AI Search |
| Teardown | `bash scripts/teardown.sh` | `bash scripts/teardown.sh` | `azd down` |

## Troubleshooting

These are hard-won lessons from live provisioning — save yourself the debugging time.

| Error | Cause | Fix |
|---|---|---|
| `Bedrock Agents is in Maintenance Mode` | You are running the old Classic version of this template | Use the current version, which uses AgentCore |
| `ResourceAlreadyExistsException` for the log group | An older version's `/aws/lambda/<env_name>-invoke` log group is still there | Delete it, then provision again |
| Early eval questions answer "not found" | The ingestion job reports complete before the index is searchable | `provision.sh` waits 90s; re-run `scripts/eval.sh` if it still happens |
| `no such index [bedrock-kb-index]` | Bedrock does NOT auto-create the OpenSearch index | `provision.sh` pre-creates it via the OpenSearch HTTP API before the KB is created |
| `Query vector has invalid dimension: 1024. Dimension should be: 1536` | Wrong vector dimension in index mapping | Titan Embed **v2** outputs 1024 dims. 1536 is v1. Index must match. |
| `403 Forbidden` on OpenSearch index creation | Manual SigV4 signing via botocore/http.client has header conflicts | Use `opensearch-py`'s `AWSV4SignerAuth` — it handles signing correctly |
| `externally-managed-environment` (pip) | Python 3.13+ on Homebrew blocks system pip | Script creates `/tmp/aoss-venv` venv automatically |
| `resourceNotFoundException` — model not found | Anthropic Claude models require submitting a use case form on new accounts | Template uses **Amazon Nova Lite** — no form required |
| `on-demand throughput isn't supported` | Newer Claude models require inference profiles (`us.` prefix), not on-demand IDs | Use `us.anthropic.claude-*` or switch to Amazon Nova models |
| KB `403 Forbidden` during creation | KB IAM role missing `aoss:APIAccessAll` on collection ARN | Added to `aws_iam_role_policy.kb_s3` |
| `AccessDeniedException` on `InvokeAgentRuntime` | The policy must cover the runtime **and** its endpoint | Both ARNs are in `terraform/lambda.tf` |
| OpenSearch collection takes time | Access policies take 60s+ to propagate after collection creation | `time_sleep` resource waits 60s before creating the Knowledge Base |

---

## ML Observability

Beyond pass/fail eval scores, this template ships an ML observability layer that runs alongside the agent and learns what "healthy" looks like for your specific document corpus.

### Architecture

```
Request
  │
  ▼
Lambda Handler
  │
  ├── AgentCore agent ──→ Knowledge Base (RAG)
  │                           │
  │                           ↓ retrieved chunks
  │
  ├── Bedrock Rerank API  ──→  Re-scores chunks with amazon.rerank-v1:0
  │                            (cross-encoder model, better than cosine alone)
  │
  ├── IsolationForest  ──→  Anomaly score from 6-d feature vector
  │   (loaded from S3)       [retrieval_mean, retrieval_std, retrieval_entropy,
  │                           chunk_count, reranker_mean, search_latency_ms]
  │
  └── CloudWatch Sink  ──→  TELEMETRY {json} → stdout
                             → CloudWatch Logs
                             → Kinesis Firehose
                             → S3 (telemetry/year=.../month=.../day=.../...)
```

### ML Models

| Model | Type | Purpose | Location |
|-------|------|---------|----------|
| `amazon.rerank-v1:0` | Cross-encoder reranker | Re-rank retrieved chunks by semantic relevance | Bedrock API |
| `IsolationForest` | Unsupervised anomaly detector | Flag unusual retrieval patterns before users notice | S3 `models/iforest.pkl` |
| `vectara/hallucination_evaluation_model` (HHEM-2.1) | Hallucination classifier | Score answer faithfulness in evals (0=faithful, 1=hallucination) | HuggingFace Hub |

### Auto-training

The `provision.sh` script:
1. Runs the eval suite 5× with `EVAL_IS_BASELINE=true` → 60 baseline rows written to S3 via Firehose
2. Trains IsolationForest on those rows and uploads `models/iforest.pkl` to S3
3. Lambda loads the model on next cold start (module-level singleton)

The GitHub Actions workflow (`.github/workflows/retrain-observability.yml`) retrains weekly on the last 30 days of telemetry in S3.

The model is trained on the six retrieval features the Lambda computes per request (the first six numeric
fields below). Today only eval runs write telemetry that the trainer can read: live requests are logged to
CloudWatch, and the optional Firehose export (`enable_firehose`) writes a format the trainer does not parse yet.

### Anomaly Detection Schema

Telemetry rows written to S3 (via CloudWatch → Firehose):

| Field | Type | Description |
|-------|------|-------------|
| `request_id` | string | Unique request UUID |
| `retrieval_score_mean` | float | Mean relevance score of retrieved chunks |
| `retrieval_score_std` | float | Std dev of retrieval scores (spread) |
| `retrieval_score_entropy` | float | Entropy of score distribution |
| `chunk_count` | int | Number of chunks retrieved |
| `reranker_score_mean` | float | Mean Bedrock Rerank score |
| `search_latency_ms` | float | Time the agent invocation took, retrieval and model included |
| `memory_enabled` | bool | Whether Lambda memory handling was enabled for the request |
| `memory_id_present` | bool | Whether a `memoryId` was sent to Bedrock |
| `memory_read_count` | int | 1 when the request had a `memoryId` to recall from |
| `memory_write_count` | int | 1 when the turn was saved to AgentCore Memory |
| `memory_summary_count` | int | Number of summaries recalled into the prompt |
| `memory_latency_ms` | float | Time the agent spent reading and writing memory |
| `anomaly_score` | float | IForest score (negative = more anomalous) |
| `is_anomaly` | bool | True if score below -0.1 threshold |

### CloudWatch Insights Queries

```kql
# Anomaly rate over last 7 days
fields @timestamp, anomaly_score, is_anomaly
| filter @message like /TELEMETRY/
| parse @message "TELEMETRY *" as json_data
| filter is_anomaly = true
| stats count() as anomaly_count by bin(1h)
| sort @timestamp desc
```

### Weekly Retrain

The `.github/workflows/retrain-observability.yml` workflow triggers every Sunday 02:00 UTC:
- Reads last 30 days of JSONL telemetry from S3
- Retrains IsolationForest on it
- Uploads new `models/iforest.pkl` → Lambda picks up on next cold start

To trigger manually:
```bash
gh workflow run retrain-observability.yml
```

## License

[MIT](LICENSE).
