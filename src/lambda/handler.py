import hashlib
import json
import math
import os
import re
import time
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

import cloudwatch_sink
import iforest_scorer

iforest_scorer.preload()

REGION      = os.environ.get("AWS_REGION", "us-east-1")
# The agent call writes memory, so botocore must not silently repeat it.
agentcore   = boto3.client(
    "bedrock-agentcore",
    region_name=REGION,
    config=Config(connect_timeout=5, read_timeout=110, retries={"max_attempts": 1, "mode": "standard"}),
)
# Rerank is an Agents for Bedrock Runtime operation; bedrock-runtime has no such method.
reranker    = boto3.client("bedrock-agent-runtime", region_name=REGION)

AGENT_RUNTIME_ARN = os.environ["AGENT_RUNTIME_ARN"]
# amazon.rerank-v1:0 is not supported in us-east-1 (only ap-northeast-1, ca-central-1, eu-central-1, us-west-2);
# cohere.rerank-v3-5:0 is. See https://docs.aws.amazon.com/bedrock/latest/userguide/rerank-supported.html
RERANK_MODEL   = os.environ.get("BEDROCK_RERANK_MODEL", "cohere.rerank-v3-5:0")
MEMORY_ENABLED = os.environ.get("MEMORY_ENABLED", "false").lower() == "true"
MEMORY_RETENTION_DAYS = int(os.environ.get("MEMORY_RETENTION_DAYS", "30"))
MEMORY_DEFAULT_ID_MODE = os.environ.get("MEMORY_DEFAULT_ID_MODE", "explicit").lower()

# Shape kept from the Classic template so existing clients keep working.
_BEDROCK_ID_PATTERN = re.compile(r"^[0-9a-zA-Z._:-]+$")


def _coerce_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return bool(value)


def _validate_bedrock_id(value, field_name: str, max_length: int = 100) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    if not normalized:
        return None
    if len(normalized) < 2 or len(normalized) > max_length or not _BEDROCK_ID_PATTERN.match(normalized):
        raise ValueError(
            f"{field_name} must be 2-{max_length} characters and match [0-9a-zA-Z._:-]+"
        )
    return normalized


def _resolve_memory_id(body: dict, session_id: str) -> tuple[str | None, str]:
    explicit_memory_id = _validate_bedrock_id(body.get("memoryId") or body.get("memory_id"), "memoryId")
    if explicit_memory_id:
        return explicit_memory_id, "explicit"

    if MEMORY_DEFAULT_ID_MODE == "user":
        user_id = _validate_bedrock_id(body.get("userId") or body.get("user_id"), "userId", max_length=95)
        if user_id:
            return f"user:{user_id}", "user"
    elif MEMORY_DEFAULT_ID_MODE == "session":
        scoped_session_id = _validate_bedrock_id(session_id, "sessionId", max_length=92)
        if scoped_session_id:
            return f"session:{scoped_session_id}", "session"

    return None, MEMORY_DEFAULT_ID_MODE


def _runtime_session_id(session_id: str, memory_id: str | None) -> str:
    """
    AgentCore needs a session id of at least 33 characters, and each one gets its own
    microVM. Including memoryId keeps one actor's live conversation from another's.
    """
    return "s-" + hashlib.sha256(f"{session_id}\x00{memory_id or ''}".encode()).hexdigest()


def _invoke_agent(payload: dict, runtime_session_id: str, attempts: int = 4) -> dict:
    for attempt in range(1, attempts + 1):
        try:
            response = agentcore.invoke_agent_runtime(
                agentRuntimeArn=AGENT_RUNTIME_ARN,
                runtimeSessionId=runtime_session_id,
                contentType="application/json",
                accept="application/json",
                payload=json.dumps(payload).encode(),
            )
            return json.loads(response["response"].read())
        except ClientError as exc:
            # Raised while a session is still starting or stopping; the request did not run.
            if exc.response.get("Error", {}).get("Code") != "RetryableConflictException" or attempt == attempts:
                raise
            time.sleep(attempt)


def _rerank(query: str, text_sources: list[str]) -> list[float]:
    """
    Call Amazon Bedrock Rerank API to re-score text sources for a query.
    Returns a list of scores in the same order as text_sources.
    Falls back to uniform scores on error.
    """
    if not text_sources:
        return []
    try:
        response = reranker.rerank(
            rerankingConfiguration={
                "type": "BEDROCK_RERANKING_MODEL",
                "bedrockRerankingConfiguration": {
                    "modelConfiguration": {"modelArn": f"arn:aws:bedrock:{os.environ.get('AWS_REGION','us-east-1')}::foundation-model/{RERANK_MODEL}"},
                    "numberOfResults": len(text_sources),
                },
            },
            sources=[
                {"type": "INLINE", "inlineDocumentSource": {"type": "TEXT", "textDocument": {"text": t}}}
                for t in text_sources
            ],
            queries=[{"type": "TEXT", "textQuery": {"text": query}}],
        )
        scores = [0.0] * len(text_sources)
        for item in response.get("results", []):
            idx = item.get("index", 0)
            if 0 <= idx < len(scores):
                scores[idx] = float(item.get("relevanceScore", 0.0))
        return scores
    except Exception as exc:
        # Rerank API availability varies by region; fall back gracefully
        import logging
        logging.getLogger(__name__).warning("Bedrock Rerank unavailable: %s", exc)
        return [1.0 / (i + 1) for i in range(len(text_sources))]


def lambda_handler(event, context):
    body       = json.loads(event.get("body") or "{}")
    message    = body.get("message", "")
    request_id = str(uuid.uuid4())

    if not message:
        return {"statusCode": 400, "body": json.dumps({"error": "message field required"})}

    try:
        session_id = _validate_bedrock_id(body.get("sessionId"), "sessionId") or str(uuid.uuid4())
        memory_id, memory_id_mode = _resolve_memory_id(body, session_id) if MEMORY_ENABLED else (None, "disabled")
    except ValueError as exc:
        return {"statusCode": 400, "body": json.dumps({"error": str(exc)})}

    end_session = _coerce_bool(body.get("endSession", False))

    # ── Invoke the agent on AgentCore Runtime ────────────────────────────────
    search_start = time.monotonic()
    result = _invoke_agent(
        {"message": message, "sessionId": session_id, "memoryId": memory_id, "endSession": end_session},
        _runtime_session_id(session_id, memory_id),
    )
    search_latency_ms = (time.monotonic() - search_start) * 1000

    if "answer" not in result:
        print(f"Agent error: {result.get('error', 'no answer in response')}")
        return {"statusCode": 502, "body": json.dumps({"error": "agent did not return an answer"})}

    answer = result["answer"]
    for citation in result.get("citations", []):
        answer += f"\n- [{citation['title']}]({citation['url']})"

    retrieved  = result.get("retrieved", [])
    raw_chunks = [r["text"] for r in retrieved]
    raw_scores = [float(r.get("score", 0.0)) for r in retrieved]
    memory     = result.get("memory") or {}

    # ── Bedrock Rerank: score the retrieved chunks ────────────────────────────
    reranker_scores = _rerank(message, raw_chunks) if raw_chunks else []

    # ── IsolationForest anomaly detection ────────────────────────────────────
    anomaly_score, is_anomaly = iforest_scorer.score(
        retrieval_scores=raw_scores or [0.0],
        reranker_scores=reranker_scores or [0.0],
        search_latency_ms=search_latency_ms,
    )

    # ── Telemetry ─────────────────────────────────────────────────────────────
    rs = raw_scores or [0.0]
    n = len(rs)
    mean_r  = sum(rs) / n
    std_r   = math.sqrt(sum((s - mean_r) ** 2 for s in rs) / n)
    total   = sum(rs) or 1e-10
    ent_r   = -sum((s / total) * math.log(s / total + 1e-10) for s in rs)
    reranker_mean = sum(reranker_scores) / len(reranker_scores) if reranker_scores else 0.0
    retrieval = {
        "retrieval_score_mean":    mean_r,
        "retrieval_score_std":     std_r,
        "retrieval_score_entropy": ent_r,
        "chunk_count":             n,
        "reranker_score_mean":     reranker_mean,
        "search_latency_ms":       search_latency_ms,
    }

    cloudwatch_sink.log_async(
        request_id=request_id,
        query=message,
        source="runtime",
        anomaly_score=anomaly_score,
        is_anomaly=is_anomaly,
        memory_enabled=MEMORY_ENABLED,
        memory_id_present=bool(memory_id),
        memory_id_mode=memory_id_mode,
        memory_session_ended=end_session if memory_id else False,
        memory_retention_days=MEMORY_RETENTION_DAYS if MEMORY_ENABLED else None,
        memory_read_count=1 if memory_id else 0,
        memory_write_count=1 if memory.get("saved") else 0,
        memory_summary_count=int(memory.get("recalled") or 0),
        memory_latency_ms=memory.get("latencyMs"),
        **retrieval,
    )

    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({
            "answer": answer,
            "sessionId": session_id,
            "memoryEnabled": MEMORY_ENABLED,
            "memoryId": memory_id if MEMORY_ENABLED else None,
            "endSession": end_session,
            "retrieval": {**retrieval, "anomaly_score": anomaly_score, "is_anomaly": is_anomaly},
        }),
    }
