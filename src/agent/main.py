"""AgentCore Runtime entry point (direct code deployment). Logic lives in rag.py."""
import logging
import os

import boto3
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from botocore.config import Config
from strands.models import BedrockModel

import rag
from memory import SessionSummaryMemory

logging.basicConfig(level=logging.INFO)

REGION = os.environ.get("AWS_REGION", "us-east-1")
MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "amazon.nova-lite-v1:0")
KNOWLEDGE_BASE_ID = os.environ["KNOWLEDGE_BASE_ID"]
MEMORY_ID = os.environ.get("MEMORY_ID", "")
MEMORY_RETENTION_DAYS = int(os.environ.get("MEMORY_RETENTION_DAYS", "30"))

app = BedrockAgentCoreApp()
history = rag.SessionHistory()
_clients: dict = {}


def _runtime_objects() -> dict:
    # Created on the first request, not at import: credentials are scoped to the session.
    if not _clients:
        session = boto3.Session(region_name=REGION)
        config = Config(retries={"max_attempts": 3, "mode": "standard"})
        _clients["kb"] = session.client("bedrock-agent-runtime", config=config)
        _clients["model"] = BedrockModel(boto_session=session, model_id=MODEL_ID, temperature=0, max_tokens=1024)
        _clients["memory"] = (
            SessionSummaryMemory(session.client("bedrock-agentcore", config=config), MEMORY_ID, MEMORY_RETENTION_DAYS)
            if MEMORY_ID
            else None
        )
    return _clients


@app.entrypoint
def invoke(payload):
    clients = _runtime_objects()
    return rag.answer_request(
        payload,
        model=clients["model"],
        retriever=rag.Retriever(clients["kb"], KNOWLEDGE_BASE_ID),
        history=history,
        memory=clients["memory"],
    )


if __name__ == "__main__":
    app.run()
