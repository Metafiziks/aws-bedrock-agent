# Plans and applies the whole stack against mocked providers: no AWS account, no credentials,
# no built packages. Run: terraform -chdir=terraform test
# This checks references, conditionals and names. It cannot tell whether AWS accepts them.

mock_provider "archive" {
  mock_data "archive_file" {
    defaults = { output_path = "mock.zip", output_md5 = "0123456789abcdef", output_base64sha256 = "bW9jaw==" }
  }
}

mock_provider "time" {}

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { arn = "arn:aws:iam::123456789012:user/x", account_id = "123456789012" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock", id = "mock" }
  }
  mock_resource "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com" }
  }
  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::mock", id = "mock" }
  }
  mock_resource "aws_opensearchserverless_collection" {
    defaults = { arn = "arn:aws:aoss:us-east-1:123456789012:collection/abc", collection_endpoint = "https://x" }
  }
  mock_resource "aws_bedrockagent_knowledge_base" {
    defaults = { arn = "arn:aws:bedrock:us-east-1:123456789012:knowledge-base/ABCDE12345", id = "ABCDE12345" }
  }
  mock_resource "aws_bedrockagentcore_memory" {
    defaults = { arn = "arn:aws:bedrock-agentcore:us-east-1:123456789012:memory/m-AbCdE12345", id = "m-AbCdE12345" }
  }
  mock_resource "aws_bedrockagentcore_agent_runtime" {
    defaults = { agent_runtime_arn = "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/a-AbCdE12345", agent_runtime_id = "a-AbCdE12345" }
  }
  mock_resource "aws_kinesis_firehose_delivery_stream" {
    defaults = { arn = "arn:aws:firehose:us-east-1:123456789012:deliverystream/x" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-east-1:123456789012:function:f" }
  }
}

variables {
  account_id = "123456789012"
}

run "defaults_without_memory" {
  command = apply
  assert {
    condition     = length(aws_bedrockagentcore_memory.session) == 0 && output.agentcore_memory_id == ""
    error_message = "no memory resource expected"
  }
  assert {
    condition     = aws_bedrockagentcore_agent_runtime.search.agent_runtime_name == "search_agent_agent"
    error_message = "unexpected runtime name"
  }
}

run "memory_github_and_long_env_name" {
  command = apply
  variables {
    env_name            = "a-25-char-environment-nam" # OpenSearch policy names cap env_name at 25
    enable_agent_memory = true
    github_repo         = "me/repo"
    alert_email         = "a@example.com"
    enable_firehose     = true
  }
  assert {
    condition     = length(aws_bedrockagentcore_memory_strategy.summary) == 1 && length(local.agent_memory_statements) == 1
    error_message = "memory, strategy and IAM statement expected"
  }
  assert {
    condition     = can(regex("^[a-zA-Z][a-zA-Z0-9_]{0,47}$", aws_bedrockagentcore_agent_runtime.search.agent_runtime_name))
    error_message = "runtime name breaks the AgentCore pattern"
  }
}

run "retention_below_agentcore_minimum_is_rejected" {
  command = plan
  variables { memory_retention_days = 3 }
  expect_failures = [var.memory_retention_days]
}
