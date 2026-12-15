terraform {
  required_version = ">= 1.5"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.75" # AgentCore code deployment and memory strategy resources
    }
    archive = {
      source  = "hashicorp/archive"
      version = ">= 2.0"
    }
    time = {
      source  = "hashicorp/time"
      version = ">= 0.9"
    }
  }
}

provider "aws" {
  region = var.region
}

data "aws_caller_identity" "current" {}

locals {
  name = var.env_name
  # AgentCore names allow letters, digits and underscores only
  agentcore_name = substr(replace(var.env_name, "-", "_"), 0, 40)
  agent_model_id = "amazon.nova-lite-v1:0"
  # amazon.rerank-v1:0 is not supported in us-east-1; Cohere Rerank 3.5 is (docs: rerank-supported)
  rerank_model = "cohere.rerank-v3-5:0"
}

# ── S3 bucket for documents (public read of docs/ for citation links) ───────
resource "aws_s3_bucket" "docs" {
  bucket        = "${var.account_id}-${local.name}-docs"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "docs" {
  bucket                  = aws_s3_bucket.docs.id
  block_public_acls       = false
  block_public_policy     = false
  ignore_public_acls      = false
  restrict_public_buckets = false
}

resource "aws_s3_bucket_policy" "docs_public_read" {
  bucket     = aws_s3_bucket.docs.id
  depends_on = [aws_s3_bucket_public_access_block.docs]

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = "*"
      Action    = "s3:GetObject"
      # docs/ only: the same bucket also holds code packages, the anomaly model and
      # telemetry rows that contain user questions.
      Resource = "${aws_s3_bucket.docs.arn}/docs/*"
    }]
  })
}

resource "aws_s3_bucket_website_configuration" "docs" {
  bucket = aws_s3_bucket.docs.id
  index_document { suffix = "index.html" }
}

# ── AWS Budgets (earns $20 credit activity) ─────────────────────────────────
resource "aws_budgets_budget" "monthly" {
  count        = var.alert_email != "" ? 1 : 0
  name         = "${local.name}-monthly-budget"
  budget_type  = "COST"
  limit_amount = "50"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }
}
