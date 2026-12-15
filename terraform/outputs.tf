output "docs_bucket" {
  value = aws_s3_bucket.docs.bucket
}

output "collection_endpoint" {
  value = aws_opensearchserverless_collection.kb.collection_endpoint
}

output "knowledge_base_id" {
  value = aws_bedrockagent_knowledge_base.docs.id
}

output "data_source_id" {
  value = aws_bedrockagent_data_source.docs.data_source_id
}

output "agent_runtime_arn" {
  value = aws_bedrockagentcore_agent_runtime.search.agent_runtime_arn
}

output "agent_runtime_id" {
  value = aws_bedrockagentcore_agent_runtime.search.agent_runtime_id
}

output "lambda_url" {
  value = aws_lambda_function_url.invoke.function_url
}

output "github_actions_role_arn" {
  value = aws_iam_role.github_actions.arn
}

output "s3_model_bucket" {
  description = "S3 bucket that stores the IsolationForest model and telemetry exports"
  value       = aws_s3_bucket.docs.bucket
}

output "s3_model_key" {
  description = "S3 key for the trained IsolationForest model"
  value       = "models/iforest.pkl"
}

output "s3_telemetry_prefix" {
  description = "S3 prefix where CloudWatch Firehose writes telemetry JSONL files"
  value       = "telemetry/"
}

output "memory_enabled" {
  description = "Whether AgentCore session-summary memory is enabled"
  value       = var.enable_agent_memory
}

output "memory_retention_days" {
  description = "Memory retention period in days"
  value       = var.memory_retention_days
}

output "agentcore_memory_id" {
  description = "AgentCore Memory ID, empty when memory is disabled"
  value       = var.enable_agent_memory ? aws_bedrockagentcore_memory.session[0].id : ""
}

output "memory_default_id_mode" {
  description = "Lambda default behavior for deriving memoryId when requests omit it"
  value       = var.memory_default_id_mode
}
