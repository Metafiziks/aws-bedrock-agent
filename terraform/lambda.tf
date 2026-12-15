# Lambda function — HTTP invoke endpoint for the agent on AgentCore Runtime
# Earns the "Create a web app using AWS Lambda" $20 credit activity

resource "aws_iam_role" "lambda" {
  name = "${local.name}-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "lambda_basic" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "lambda_bedrock" {
  role = aws_iam_role.lambda.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "InvokeAgentRuntime"
        Effect = "Allow"
        Action = ["bedrock-agentcore:InvokeAgentRuntime"]
        Resource = [
          aws_bedrockagentcore_agent_runtime.search.agent_runtime_arn,
          "${aws_bedrockagentcore_agent_runtime.search.agent_runtime_arn}/runtime-endpoint/*",
        ]
      },
      {
        Sid      = "BedrockRerank"
        Effect   = "Allow"
        Action   = ["bedrock:Rerank"]
        Resource = "*" # Rerank has no resource-level permissions
      },
      {
        Sid      = "BedrockRerankModel"
        Effect   = "Allow"
        Action   = ["bedrock:InvokeModel"]
        Resource = "arn:aws:bedrock:${var.region}::foundation-model/${local.rerank_model}"
      },
      {
        Sid      = "S3ModelRead"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:HeadObject"]
        Resource = "${aws_s3_bucket.docs.arn}/models/*"
      }
    ]
  })
}

data "archive_file" "lambda" {
  type        = "zip"
  source_dir  = "${path.module}/lambda_build"
  output_path = "${path.module}/lambda.zip"
  depends_on  = []
}

# Upload Lambda zip to S3 (package is >67 MB due to numpy/sklearn; direct upload limit is 50 MB)
resource "aws_s3_object" "lambda_zip" {
  bucket = aws_s3_bucket.docs.bucket
  key    = "lambda/invoke.zip"
  source = data.archive_file.lambda.output_path
  etag   = data.archive_file.lambda.output_md5
}

resource "aws_lambda_function" "invoke" {
  function_name    = "${local.name}-invoke"
  role             = aws_iam_role.lambda.arn
  handler          = "handler.lambda_handler"
  runtime          = "python3.12"
  s3_bucket        = aws_s3_object.lambda_zip.bucket
  s3_key           = aws_s3_object.lambda_zip.key
  source_code_hash = data.archive_file.lambda.output_base64sha256
  timeout          = 120
  memory_size      = 1024 # scikit-learn does not fit in the 128 MB default, and imports faster with more CPU

  environment {
    variables = {
      AGENT_RUNTIME_ARN      = aws_bedrockagentcore_agent_runtime.search.agent_runtime_arn
      S3_MODEL_BUCKET        = aws_s3_bucket.docs.bucket
      S3_MODEL_KEY           = "models/iforest.pkl"
      BEDROCK_RERANK_MODEL   = local.rerank_model
      MEMORY_ENABLED         = tostring(var.enable_agent_memory)
      MEMORY_RETENTION_DAYS  = tostring(var.memory_retention_days)
      MEMORY_DEFAULT_ID_MODE = var.memory_default_id_mode
    }
  }

  # Created first so Lambda does not auto-create an unmanaged log group
  depends_on = [aws_cloudwatch_log_group.agent]
}

resource "aws_lambda_function_url" "invoke" {
  function_name      = aws_lambda_function.invoke.function_name
  authorization_type = "NONE"

  cors {
    allow_origins = ["*"]
    allow_methods = ["POST"]
    allow_headers = ["Content-Type"]
  }
}
