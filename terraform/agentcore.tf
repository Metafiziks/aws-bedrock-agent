# Amazon Bedrock AgentCore: the agent code (src/agent) on Runtime, plus optional Memory.

# ── Execution role for the Runtime ──────────────────────────────────────────
resource "aws_iam_role" "agent_runtime" {
  name = "${local.name}-agent-runtime-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "bedrock-agentcore.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.account_id }
        ArnLike      = { "aws:SourceArn" = "arn:aws:bedrock-agentcore:${var.region}:${var.account_id}:*" }
      }
    }]
  })
}

locals {
  runtime_log_group_arn = "arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws/bedrock-agentcore/runtimes/*"

  agent_runtime_statements = [
    {
      Effect   = "Allow"
      Action   = ["logs:CreateLogGroup", "logs:DescribeLogStreams"]
      Resource = [local.runtime_log_group_arn]
    },
    {
      Effect   = "Allow"
      Action   = ["logs:DescribeLogGroups"]
      Resource = ["arn:aws:logs:${var.region}:${var.account_id}:log-group:*"]
    },
    {
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = ["${local.runtime_log_group_arn}:log-stream:*"]
    },
    {
      Effect   = "Allow"
      Action   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets"]
      Resource = ["*"]
    },
    {
      Effect   = "Allow"
      Action   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
      Resource = ["arn:aws:bedrock:${var.region}::foundation-model/${local.agent_model_id}"]
    },
    {
      Effect   = "Allow"
      Action   = ["bedrock:Retrieve"]
      Resource = [aws_bedrockagent_knowledge_base.docs.arn]
    },
  ]

  agent_memory_statements = [for memory in aws_bedrockagentcore_memory.session : {
    Effect   = "Allow"
    Action   = ["bedrock-agentcore:CreateEvent", "bedrock-agentcore:RetrieveMemoryRecords"]
    Resource = [memory.arn]
  }]
}

resource "aws_iam_role_policy" "agent_runtime" {
  role = aws_iam_role.agent_runtime.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = concat(local.agent_runtime_statements, local.agent_memory_statements)
  })
}

# AgentCore validates the role when the runtime is created; IAM takes a moment to propagate
resource "time_sleep" "wait_for_agent_role" {
  create_duration = "20s"
  depends_on      = [aws_iam_role_policy.agent_runtime]
}

# ── Memory (optional): replaces Classic SESSION_SUMMARY ─────────────────────
resource "aws_bedrockagentcore_memory" "session" {
  count                 = var.enable_agent_memory ? 1 : 0
  name                  = "${local.agentcore_name}_memory"
  event_expiry_duration = var.memory_retention_days
}

resource "aws_bedrockagentcore_memory_strategy" "summary" {
  count     = var.enable_agent_memory ? 1 : 0
  memory_id = aws_bedrockagentcore_memory.session[0].id
  name      = "session_summary"
  type      = "SUMMARIZATION"
  # Must match NAMESPACE_PREFIX in src/agent/memory.py
  namespace_templates = ["/summaries/{actorId}/{sessionId}/"]
}

# ── Runtime (direct code deployment, no container image) ────────────────────
# scripts/build_packages.sh fills agent_build/ with Linux arm64 wheels and the sources.
data "archive_file" "agent" {
  type        = "zip"
  source_dir  = "${path.module}/agent_build"
  output_path = "${path.module}/agent.zip"
}

# The key carries the content hash so a code change produces a new runtime version
resource "aws_s3_object" "agent_zip" {
  bucket = aws_s3_bucket.docs.bucket
  key    = "agent/${data.archive_file.agent.output_md5}.zip"
  source = data.archive_file.agent.output_path
}

resource "aws_bedrockagentcore_agent_runtime" "search" {
  agent_runtime_name = "${local.agentcore_name}_agent"
  role_arn           = aws_iam_role.agent_runtime.arn

  agent_runtime_artifact {
    code_configuration {
      runtime     = "PYTHON_3_13"
      entry_point = ["main.py"]
      code {
        s3 {
          bucket = aws_s3_object.agent_zip.bucket
          prefix = aws_s3_object.agent_zip.key
        }
      }
    }
  }

  network_configuration {
    network_mode = "PUBLIC"
  }

  # 600s idle matches the Classic template's session TTL
  lifecycle_configuration = [{
    idle_runtime_session_timeout = 600
    max_lifetime                 = 28800
  }]

  environment_variables = {
    BEDROCK_MODEL_ID      = local.agent_model_id
    KNOWLEDGE_BASE_ID     = aws_bedrockagent_knowledge_base.docs.id
    MEMORY_ID             = var.enable_agent_memory ? aws_bedrockagentcore_memory.session[0].id : ""
    MEMORY_RETENTION_DAYS = tostring(var.memory_retention_days)
  }

  depends_on = [time_sleep.wait_for_agent_role, aws_bedrockagentcore_memory_strategy.summary]
}
