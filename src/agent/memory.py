"""
AgentCore Memory: the replacement for Bedrock Agents Classic SESSION_SUMMARY memory.

Each turn is written as a short-term event. A SUMMARIZATION strategy on the memory
resource turns events into per-session summaries in the background, so there is no
"end session" call to make. Recall searches every session summary of one actor.

Memory failures never fail a request: they are logged and reported in the response.
"""
from __future__ import annotations

import datetime
import hashlib
import logging

logger = logging.getLogger(__name__)

# Must match the strategy's namespace template in terraform/agentcore.tf.
NAMESPACE_PREFIX = "/summaries/"
TOP_K = 5


def scoped_id(prefix: str, value: str) -> str:
    """
    Map a caller's memoryId/sessionId onto the AgentCore id character set.

    memoryId allows dots ("jane.doe"), AgentCore actor ids do not. Hashing keeps the
    mapping collision-free, and the trailing slash in the namespace keeps one actor's
    records from matching another's by prefix.
    """
    return f"{prefix}-{hashlib.sha256(value.encode()).hexdigest()[:48]}"


class SessionSummaryMemory:
    def __init__(self, client, memory_id: str, retention_days: int = 30, top_k: int = TOP_K):
        self.client = client
        self.memory_id = memory_id
        self.retention_days = retention_days
        self.top_k = top_k

    def recall(self, user_memory_id: str, query: str) -> list[str]:
        try:
            response = self.client.retrieve_memory_records(
                memoryId=self.memory_id,
                namespacePath=f"{NAMESPACE_PREFIX}{scoped_id('actor', user_memory_id)}/",
                searchCriteria={"searchQuery": query[:10000], "topK": self.top_k},
            )
        except Exception as exc:  # noqa: BLE001 - memory is continuity only
            logger.warning("Memory recall failed (%s): %s", type(exc).__name__, exc)
            return []
        # Events expire on their own, long-term records do not, so enforce retention here.
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=self.retention_days)
        records = []
        for record in response.get("memoryRecordSummaries", []):
            created = record.get("createdAt")
            text = record.get("content", {}).get("text", "")
            if text and not (created and created < cutoff) and text not in records:
                records.append(text)
        return records

    def save(self, user_memory_id: str, session_id: str, question: str, answer: str) -> bool:
        try:
            self.client.create_event(
                memoryId=self.memory_id,
                actorId=scoped_id("actor", user_memory_id),
                sessionId=scoped_id("session", session_id),
                eventTimestamp=datetime.datetime.now(datetime.timezone.utc),
                payload=[
                    {"conversational": {"role": "USER", "content": {"text": question[:100000]}}},
                    {"conversational": {"role": "ASSISTANT", "content": {"text": answer[:100000]}}},
                ],
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Memory save failed (%s): %s", type(exc).__name__, exc)
            return False
