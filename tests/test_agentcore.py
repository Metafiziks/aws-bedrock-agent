"""Offline tests for the AgentCore deployment. Run: python3 -m unittest discover -s tests

No AWS calls. The agent tests run the real Strands loop with a scripted model. API request
shapes are checked by botocore's Stubber against the SDK's service models.
"""

import datetime
import importlib.util
import io
import json
import os
import pickle
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import boto3
import numpy as np
from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber
from strands.models.model import Model

ROOT = Path(__file__).resolve().parents[1]
# Appended, not prepended: src/protected also has a module called "handler".
sys.path += [str(ROOT), str(ROOT / "src" / "agent"), str(ROOT / "src" / "lambda"), str(ROOT / "scripts")]

os.environ.setdefault("AWS_REGION", "us-east-1")
RUNTIME_ARN = "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/search_agent_agent-AbCdE12345"
os.environ.setdefault("AGENT_RUNTIME_ARN", RUNTIME_ARN)
os.environ.setdefault("KNOWLEDGE_BASE_ID", "ABCDE12345")

import iforest_scorer  # noqa: E402
import memory as agent_memory  # noqa: E402
import rag  # noqa: E402
import run_evals  # noqa: E402
import update_agent_runtime as updater  # noqa: E402
from observability import isolation_forest  # noqa: E402
from observability.shared import features  # noqa: E402


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lambda_handler = load_module("sample_lambda_handler", ROOT / "src" / "lambda" / "handler.py")

MEMORY_ID = "search_agent_memory-AbCdE12345"


def client(service):
    return boto3.client(service, region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")


def kb_hit(name, text, score=0.8, bucket="docs-bucket"):
    return {
        "content": {"text": text},
        "location": {"type": "S3", "s3Location": {"uri": f"s3://{bucket}/docs/{name}"}},
        "score": score,
    }


class FakeKnowledgeBase:
    def __init__(self, by_query=None, default=None):
        self.by_query, self.default, self.queries = by_query or {}, default or [], []

    def retrieve(self, **kwargs):
        query = kwargs["retrievalQuery"]["text"]
        self.queries.append(query)
        return {"retrievalResults": self.by_query.get(query, self.default)}


class ScriptedModel(Model):
    """A Strands model that plays back replies: a string, or ("search", query) for a tool call."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def update_config(self, **kwargs):
        pass

    def get_config(self):
        return {}

    async def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):
        raise NotImplementedError
        yield

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        self.requests.append({"messages": json.loads(json.dumps(messages)), "system": system_prompt,
                              "tools": [t["name"] for t in tool_specs or []]})
        reply = self.replies.pop(0)
        yield {"messageStart": {"role": "assistant"}}
        if isinstance(reply, tuple):
            use = {"toolUseId": f"t{len(self.requests)}", "name": "search_documents"}
            yield {"contentBlockStart": {"start": {"toolUse": use}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps({"query": reply[1]})}}}}
            stop = "tool_use"
        else:
            yield {"contentBlockStart": {"start": {}}}
            yield {"contentBlockDelta": {"delta": {"text": reply}}}
            stop = "end_turn"
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": stop}}


def text_of(message):
    return "".join(block.get("text", "") for block in message["content"])


PASSAGES = [
    {"title": "a.txt", "url": "https://b.s3.amazonaws.com/docs/a.txt", "text": "A", "score": 0.9},
    {"title": "b.txt", "url": "https://b.s3.amazonaws.com/docs/b.txt", "text": "B", "score": 0.5},
    {"title": "a.txt", "url": "https://b.s3.amazonaws.com/docs/a.txt", "text": "A2", "score": 0.4},
]


class CitationTests(unittest.TestCase):
    def resolve(self, raw, passages=PASSAGES):
        return rag.resolve_citations(raw, passages)

    def test_markers_become_one_link_per_cited_file_and_leave_the_text(self):
        answer, citations = self.resolve("Stop the press [1]. Tag it out [3, 1].")
        self.assertEqual(answer, "Stop the press. Tag it out.")
        self.assertEqual([c["title"] for c in citations], ["a.txt"])

    def test_only_cited_passages_are_listed(self):
        self.assertEqual([c["title"] for c in self.resolve("Check it [2].")[1]], ["b.txt"])

    def test_invented_markers_and_links_are_not_trusted(self):
        answer, citations = self.resolve("See [b.txt](https://evil.example/b.txt) now [9].")
        self.assertNotIn("evil", answer)
        self.assertEqual([c["url"] for c in citations], ["https://b.s3.amazonaws.com/docs/b.txt"])

    def test_an_answer_without_markers_gets_no_sources(self):
        self.assertEqual(self.resolve("You prefer bullets."), ("You prefer bullets.", []))

    def test_refusals_seen_live_become_the_exact_message_without_sources(self):
        tail = " Please check with your supervisor or try rephrasing your question."
        for raw in (
            rag.NOT_FOUND_MESSAGE,
            f'"{rag.NOT_FOUND_MESSAGE}" [1]',
            f"<response>\n{rag.NOT_FOUND_MESSAGE}\n</response>",
            "I couldn't find information about the plant manager in the available documentation." + tail,
            "<response>I couldn't find information about welding PPE in the documentation [2]." + tail,
            "The information about the capital of France is not available in the provided documentation." + tail,
            "I'm sorry, but I cannot find that.",
            "There is no information about torque values.",
            "I need more details.",
            "",
        ):
            self.assertEqual(self.resolve(raw), (rag.NOT_FOUND_MESSAGE, []), raw)

    def test_a_cited_partial_answer_is_not_mistaken_for_a_refusal(self):
        answer, citations = self.resolve("I could not find a torque value, but loose fasteners must be reported [1].")
        self.assertIn("loose fasteners", answer)
        self.assertEqual(len(citations), 1)
        for raw in ("Do not use equipment that is not available [1].", "The documents say not to bypass guards [1]."):
            self.assertEqual(len(self.resolve(raw)[1]), 1, raw)

    def test_thinking_and_wrapper_tags_are_removed(self):
        answer, _ = self.resolve("<thinking>use [2]</thinking><response>Lock out power [1].</response>")
        self.assertEqual(answer, "Lock out power.")

    def test_retriever_numbers_passages_once_and_builds_encoded_links(self):
        kb = FakeKnowledgeBase(default=[kb_hit("safety/my file.txt", "t"), kb_hit("x.txt", "")])
        retriever = rag.Retriever(kb, "ABCDE12345")
        self.assertEqual([n for n, _ in retriever.search("q")], [1])
        self.assertEqual([n for n, _ in retriever.search("q again")], [1])
        self.assertEqual(retriever.passages[0]["url"], "https://docs-bucket.s3.amazonaws.com/docs/safety/my%20file.txt")
        self.assertEqual(retriever.passages[0]["score"], 0.8)


class FakeMemory:
    def __init__(self, records=()):
        self.records, self.saved, self.recalls = list(records), [], []

    def recall(self, memory_id, query):
        self.recalls.append(memory_id)
        return self.records

    def save(self, memory_id, session_id, question, answer):
        self.saved.append((memory_id, session_id, question, answer))
        return True


class AgentLoopTests(unittest.TestCase):
    def ask(self, model, message="How do I check the press?", memory=None, history=None, kb=None, **payload):
        self.kb = kb or FakeKnowledgeBase(default=[kb_hit("press.txt", "Check the fluid level.")])
        return rag.answer_request(
            {"message": message, "sessionId": "s1", **payload},
            model=model,
            retriever=rag.Retriever(self.kb, "ABCDE12345"),
            history=history or rag.SessionHistory(),
            memory=memory,
        )

    def test_the_question_is_always_retrieved_first_and_the_answer_is_cited(self):
        model = ScriptedModel("Check the fluid level [1].")
        result = self.ask(model)
        self.assertEqual(result["answer"], "Check the fluid level.")
        self.assertEqual(result["citations"][0]["title"], "press.txt")
        self.assertEqual(result["retrieved"][0]["text"], "Check the fluid level.")
        self.assertEqual(self.kb.queries, ["How do I check the press?"])
        prompt = text_of(model.requests[0]["messages"][-1])
        self.assertIn("[1] (press.txt)\nCheck the fluid level.", prompt)
        self.assertEqual(model.requests[0]["tools"], ["search_documents"])
        self.assertIn("STRICT RULES", model.requests[0]["system"])

    def test_the_agent_can_search_again_and_cite_the_new_passage(self):
        kb = FakeKnowledgeBase({"pump": [kb_hit("pump.txt", "Inspect the pump.")]},
                               default=[kb_hit("press.txt", "Check the fluid level.")])
        result = self.ask(ScriptedModel(("search", "pump"), "Inspect the pump [2]."), kb=kb)
        self.assertEqual([c["title"] for c in result["citations"]], ["pump.txt"])
        self.assertEqual(len(result["retrieved"]), 2)

    def test_extra_searches_are_capped(self):
        calls = [("search", f"q{i}") for i in range(4)]
        model = ScriptedModel(*calls, "Done [1].")
        self.ask(model)
        self.assertEqual(self.kb.queries[1:], ["q0", "q1"])

    def test_history_is_kept_per_session_and_cleared_by_end_session(self):
        history = rag.SessionHistory()
        self.ask(ScriptedModel("First [1]."), history=history)
        model = ScriptedModel("Second [1].")
        self.ask(model, message="and then?", history=history, endSession=True)
        earlier = [text_of(m) for m in model.requests[0]["messages"][:-1]]
        self.assertEqual(earlier, ["How do I check the press?", "First [1]."])
        model = ScriptedModel("Third [1].")
        self.ask(model, history=history)
        self.assertEqual(len(model.requests[0]["messages"]), 1)

    def test_one_actors_history_is_not_shown_to_another(self):
        history = rag.SessionHistory()
        self.ask(ScriptedModel("First [1]."), history=history, memory=FakeMemory(), memoryId="alice")
        model = ScriptedModel("Second [1].")
        self.ask(model, history=history, memory=FakeMemory(), memoryId="bob")
        self.assertEqual(len(model.requests[0]["messages"]), 1)

    def test_history_is_bounded(self):
        history = rag.SessionHistory(max_turns=2, max_sessions=2)
        for key in ("a", "b", "c"):
            for i in range(3):
                history.add(key, f"q{i}", f"a{i}")
        self.assertEqual(history.messages("a"), [])
        self.assertEqual(len(history.messages("c")), 4)

    def test_memory_is_recalled_into_the_prompt_and_the_turn_is_saved(self):
        memory = FakeMemory(["Prefers a short bullet list."])
        model = ScriptedModel("A short bullet list.")
        result = self.ask(model, message="What format do I like?", memory=memory, memoryId="alice")
        self.assertIn("Prefers a short bullet list.", text_of(model.requests[0]["messages"][-1]))
        self.assertEqual(result["citations"], [])
        self.assertEqual(memory.saved, [("alice", "s1", "What format do I like?", "A short bullet list.")])
        self.assertEqual(result["memory"]["recalled"], 1)
        self.assertTrue(result["memory"]["saved"])

    def test_without_a_memory_id_memory_is_not_touched(self):
        memory = FakeMemory()
        result = self.ask(ScriptedModel("Fine [1]."), memory=memory)
        self.assertEqual((memory.recalls, memory.saved), ([], []))
        self.assertIsNone(result["memory"]["latencyMs"])

    def test_empty_message_is_an_error(self):
        self.assertIn("error", self.ask(ScriptedModel(), message=""))

    def test_runtime_entry_point_serves_the_agentcore_contract(self):
        from starlette.testclient import TestClient

        import main

        kb = FakeKnowledgeBase(default=[kb_hit("press.txt", "Check the fluid level.")])
        objects = {"kb": kb, "model": ScriptedModel("Check it [1]."), "memory": None}
        with mock.patch.object(main, "_runtime_objects", return_value=objects):
            http = TestClient(main.app)
            self.assertEqual(http.get("/ping").status_code, 200)
            response = http.post("/invocations", json={"message": "leak?", "sessionId": "s"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["citations"][0]["title"], "press.txt")


class MemoryTests(unittest.TestCase):
    def test_scoped_ids_fit_the_agentcore_character_sets(self):
        model = client("bedrock-agentcore").meta.service_model.operation_model("CreateEvent")
        members = model.input_shape.members
        for raw in ("jane.doe", "user:jane", "a" * 100, "eval:memory-case:ab12"):
            for prefix, member in (("actor", "actorId"), ("session", "sessionId")):
                value = agent_memory.scoped_id(prefix, raw)
                limits = members[member].metadata
                self.assertRegex(value, f"^(?:{limits['pattern']})$")
                self.assertLessEqual(len(value), limits["max"])
        self.assertNotEqual(agent_memory.scoped_id("actor", "a.b"), agent_memory.scoped_id("actor", "a_b"))

    def test_save_sends_a_valid_create_event_request(self):
        api = client("bedrock-agentcore")
        now = datetime.datetime.now(datetime.timezone.utc)
        actor = agent_memory.scoped_id("actor", "jane.doe")
        session = agent_memory.scoped_id("session", "s.1")
        expected = {
            "memoryId": MEMORY_ID, "actorId": actor, "sessionId": session, "eventTimestamp": ANY,
            "payload": [{"conversational": {"role": "USER", "content": {"text": "q"}}},
                        {"conversational": {"role": "ASSISTANT", "content": {"text": "a"}}}],
        }
        with Stubber(api) as stub:
            stub.add_response("create_event", {"event": {
                "memoryId": MEMORY_ID, "actorId": actor, "sessionId": session, "eventId": "1#ab",
                "eventTimestamp": now, "payload": []}}, expected)
            self.assertTrue(agent_memory.SessionSummaryMemory(api, MEMORY_ID).save("jane.doe", "s.1", "q", "a"))

    def test_recall_searches_one_actor_and_honours_retention(self):
        api = client("bedrock-agentcore")
        now = datetime.datetime.now(datetime.timezone.utc)

        def record(text, age_days):
            return {"memoryRecordId": "mem-" + "0" * 40, "content": {"text": text}, "memoryStrategyId": "s",
                    "namespaces": [], "createdAt": now - datetime.timedelta(days=age_days)}

        actor = agent_memory.scoped_id("actor", "jane")
        with Stubber(api) as stub:
            stub.add_response(
                "retrieve_memory_records",
                {"memoryRecordSummaries": [record("fresh", 1), record("stale", 40), record("fresh", 2)]},
                {"memoryId": MEMORY_ID, "namespacePath": f"/summaries/{actor}/",
                 "searchCriteria": {"searchQuery": "q", "topK": 5}},
            )
            memory = agent_memory.SessionSummaryMemory(api, MEMORY_ID, retention_days=30)
            self.assertEqual(memory.recall("jane", "q"), ["fresh"])

    def test_memory_failures_never_fail_the_request(self):
        api = client("bedrock-agentcore")
        with Stubber(api) as stub, self.assertLogs("memory", "WARNING"):
            stub.add_client_error("retrieve_memory_records", "AccessDeniedException")
            stub.add_client_error("create_event", "ThrottledException")
            memory = agent_memory.SessionSummaryMemory(api, MEMORY_ID)
            self.assertEqual(memory.recall("jane", "q"), [])
            self.assertFalse(memory.save("jane", "s", "q", "a"))

    def test_terraform_namespace_matches_the_recall_prefix(self):
        tf = (ROOT / "terraform" / "agentcore.tf").read_text()
        template = re.search(r'namespace_templates = \["([^"]+)"\]', tf).group(1)
        self.assertEqual(template, agent_memory.NAMESPACE_PREFIX + "{actorId}/{sessionId}/")


AGENT_REPLY = {
    "answer": "Stop the machine.",
    "citations": [{"title": "press.txt", "url": "https://b.s3.amazonaws.com/docs/press.txt"}],
    "retrieved": [{"text": "one", "score": 0.9, "title": "press.txt", "url": "u"},
                  {"text": "two", "score": 0.3, "title": "press.txt", "url": "u"}],
    "memory": {"recalled": 0, "saved": False, "latencyMs": None},
}


def runtime_response(payload):
    raw = json.dumps(payload).encode()
    return {"contentType": "application/json", "statusCode": 200, "runtimeSessionId": "s",
            "response": StreamingBody(io.BytesIO(raw), len(raw))}


class LambdaTests(unittest.TestCase):
    def setUp(self):
        self.api = client("bedrock-agentcore")
        self.stub = Stubber(self.api)
        self.stub.activate()
        self.addCleanup(self.stub.deactivate)
        for target, value in (("agentcore", self.api), ("_rerank", lambda q, t: [0.7] * len(t))):
            patcher = mock.patch.object(lambda_handler, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.telemetry = []
        patcher = mock.patch.object(lambda_handler.cloudwatch_sink, "_emit", self.telemetry.append)
        patcher.start()
        self.addCleanup(patcher.stop)

    def invoke(self, **body):
        return lambda_handler.lambda_handler({"body": json.dumps(body)}, None)

    def expect(self, payload, session_id, memory_id=None, end=False, reply=AGENT_REPLY):
        self.stub.add_response("invoke_agent_runtime", runtime_response(reply), {
            "agentRuntimeArn": RUNTIME_ARN,
            "runtimeSessionId": lambda_handler._runtime_session_id(session_id, memory_id),
            "contentType": "application/json",
            "accept": "application/json",
            "payload": json.dumps({"message": payload, "sessionId": session_id,
                                   "memoryId": memory_id, "endSession": end}).encode(),
        })

    def test_answer_keeps_the_original_response_shape_with_citations(self):
        self.expect("leak?", "session-001")
        response = self.invoke(message="leak?", sessionId="session-001")
        body = json.loads(response["body"])
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(body["answer"], "Stop the machine.\n- [press.txt](https://b.s3.amazonaws.com/docs/press.txt)")
        self.assertEqual(body["sessionId"], "session-001")
        self.assertEqual((body["memoryEnabled"], body["memoryId"], body["endSession"]), (False, None, False))
        self.assertEqual(run_evals.re.findall(r"\[([^\]]+\.txt)\]", body["answer"]), ["press.txt"])
        row = self.telemetry[0]
        self.assertEqual((row["chunk_count"], row["retrieval_score_mean"], row["reranker_score_mean"]), (2, 0.6, 0.7))
        self.assertEqual(body["retrieval"]["chunk_count"], 2)

    def test_runtime_session_ids_are_long_enough_and_actor_scoped(self):
        shape = self.api.meta.service_model.operation_model("InvokeAgentRuntime").input_shape
        minimum = shape.members["runtimeSessionId"].metadata["min"]
        ids = {lambda_handler._runtime_session_id(s, m) for s, m in (("a", None), ("a", "x"), ("a", "y"), ("b", None))}
        self.assertEqual(len(ids), 4)
        self.assertTrue(all(len(i) >= minimum for i in ids))

    def test_memory_id_is_passed_only_when_memory_is_enabled(self):
        self.expect("hi", "s1", memory_id=None)
        self.invoke(message="hi", sessionId="s1", memoryId="jane")
        with mock.patch.object(lambda_handler, "MEMORY_ENABLED", True), \
             mock.patch.object(lambda_handler, "MEMORY_DEFAULT_ID_MODE", "user"):
            self.expect("hi", "s1", memory_id="user:jane", end=True)
            body = json.loads(self.invoke(message="hi", sessionId="s1", userId="jane", endSession=True)["body"])
        self.assertEqual(body["memoryId"], "user:jane")
        self.stub.assert_no_pending_responses()

    def test_a_session_that_is_still_starting_is_retried(self):
        self.stub.add_client_error("invoke_agent_runtime", "RetryableConflictException")
        self.expect("hi", "s1")
        with mock.patch.object(lambda_handler.time, "sleep"):
            self.assertEqual(self.invoke(message="hi", sessionId="s1")["statusCode"], 200)

    def test_other_errors_are_not_retried(self):
        self.stub.add_client_error("invoke_agent_runtime", "AccessDeniedException")
        with self.assertRaises(ClientError):
            self.invoke(message="hi", sessionId="s1")

    def test_an_agent_error_is_a_502_without_details(self):
        self.expect("hi", "s1", reply={"error": "secret detail"})
        with mock.patch("builtins.print"):
            response = self.invoke(message="hi", sessionId="s1")
        self.assertEqual(response["statusCode"], 502)
        self.assertNotIn("secret", response["body"])

    def test_bad_requests_never_reach_the_agent(self):
        self.assertEqual(self.invoke()["statusCode"], 400)
        self.assertEqual(self.invoke(message="hi", sessionId="bad id!")["statusCode"], 400)


class ObservabilityTests(unittest.TestCase):
    """A model trained from telemetry rows must be usable by the Lambda scorer."""

    def rows(self, n=40):
        rng = np.random.default_rng(0)
        return [{"retrieval_score_mean": float(rng.normal(0.6, 0.02)), "retrieval_score_std": 0.05,
                 "retrieval_score_entropy": 1.6, "chunk_count": 5, "reranker_score_mean": float(rng.normal(0.7, 0.02)),
                 "search_latency_ms": float(rng.normal(3000, 100)), "latency_ms": 3100, "answer_length": 300}
                for _ in range(n)]

    def test_trained_model_scores_the_lambdas_feature_vector(self):
        X = np.array([features.serving_features(r) for r in self.rows()])
        model = pickle.loads(pickle.dumps(isolation_forest.train(X)))
        with mock.patch.object(iforest_scorer, "_model", model):
            normal = iforest_scorer.score([0.6] * 5, [0.7] * 5, 3000)
            odd = iforest_scorer.score([0.01], [0.01], 90000)
        self.assertNotEqual(normal, (0.0, False), "scoring failed and fell back")
        self.assertTrue(odd[1])
        self.assertLess(odd[0], normal[0])

    def test_training_scripts_use_the_serving_features(self):
        for name in ("train_baseline.py", "retrain.py"):
            self.assertIn("serving_features", (ROOT / "observability" / name).read_text())
        self.assertEqual(features.serving_features({}).shape, (len(features.RETRIEVAL_FEATURE_NAMES),))

    def test_eval_telemetry_records_what_the_lambda_measured(self):
        body = {"retrieval": {name: i + 1 for i, name in enumerate(features.RETRIEVAL_FEATURE_NAMES)}}
        row = run_evals.retrieval_telemetry(body)
        self.assertEqual(list(features.serving_features(row)), [1, 2, 3, 4, 5, 6])


class LatencyTests(unittest.TestCase):
    def test_a_multi_turn_case_counts_each_request_not_their_sum(self):
        cases = [{"scores": {}, "latency_ms": 100} for _ in range(19)]
        cases.append({"scores": {}, "latency_ms": 9000, "request_latencies_ms": [3000, 3000, 3000]})
        self.assertEqual(run_evals.build_summary(cases)["p95_latency_ms"], 3000)

    def test_the_anomaly_model_is_loaded_at_init(self):
        self.assertIn("iforest_scorer.preload()", (ROOT / "src" / "lambda" / "handler.py").read_text())


class HallucinationScoreTests(unittest.TestCase):
    def test_a_scorer_that_cannot_run_reports_nothing_rather_than_a_number(self):
        from observability.shared import hhem

        with mock.patch.object(hhem, "_pipeline", side_effect=ImportError("no torch")), \
             self.assertLogs(hhem.__name__, "WARNING"):
            self.assertIsNone(hhem.HHEMScorer().score("q", "a"))


class RerankTests(unittest.TestCase):
    def test_rerank_is_a_real_operation_on_the_client_used(self):
        """The template once called rerank on bedrock-runtime, and every call silently fell back."""
        api = lambda_handler.reranker
        self.assertEqual(api.meta.service_model.service_name, "bedrock-agent-runtime")
        with Stubber(api) as stub:
            stub.add_response("rerank", {"results": [{"index": 1, "relevanceScore": 0.9},
                                                     {"index": 0, "relevanceScore": 0.1}]},
                              {"rerankingConfiguration": ANY, "sources": ANY, "queries": ANY})
            stub.add_client_error("rerank", "AccessDeniedException")
            self.assertEqual(lambda_handler._rerank("q", ["a", "b"]), [0.1, 0.9])
            with self.assertLogs(lambda_handler.__name__, "WARNING"):
                self.assertEqual(lambda_handler._rerank("q", ["a", "b"]), [1.0, 0.5])


CURRENT_RUNTIME = {
    "agentRuntimeArn": RUNTIME_ARN, "agentRuntimeName": "search_agent_agent",
    "agentRuntimeId": "search_agent_agent-AbCdE12345", "agentRuntimeVersion": "1",
    "createdAt": datetime.datetime(2026, 1, 1), "lastUpdatedAt": datetime.datetime(2026, 1, 1),
    "roleArn": "arn:aws:iam::123456789012:role/r", "status": "READY",
    "networkConfiguration": {"networkMode": "PUBLIC"},
    "lifecycleConfiguration": {"idleRuntimeSessionTimeout": 600, "maxLifetime": 28800},
    "environmentVariables": {"KNOWLEDGE_BASE_ID": "ABCDE12345"},
    "agentRuntimeArtifact": {"codeConfiguration": {
        "code": {"s3": {"bucket": "b", "prefix": "agent/old.zip"}}, "runtime": "PYTHON_3_13", "entryPoint": ["main.py"]}},
}


class RuntimeUpdateTests(unittest.TestCase):
    def stubbed(self, final_status):
        api = client("bedrock-agentcore-control")
        stub = Stubber(api)
        runtime_id = CURRENT_RUNTIME["agentRuntimeId"]
        expected = {
            "agentRuntimeId": runtime_id,
            "roleArn": CURRENT_RUNTIME["roleArn"],
            "networkConfiguration": CURRENT_RUNTIME["networkConfiguration"],
            "lifecycleConfiguration": CURRENT_RUNTIME["lifecycleConfiguration"],
            "environmentVariables": CURRENT_RUNTIME["environmentVariables"],
            "agentRuntimeArtifact": {"codeConfiguration": {
                "code": {"s3": {"bucket": "b", "prefix": "agent/new.zip"}},
                "runtime": "PYTHON_3_13", "entryPoint": ["main.py"]}},
        }
        stub.add_response("get_agent_runtime", CURRENT_RUNTIME, {"agentRuntimeId": runtime_id})
        stub.add_response("update_agent_runtime", {
            "agentRuntimeArn": RUNTIME_ARN, "agentRuntimeId": runtime_id, "agentRuntimeVersion": "2",
            "createdAt": CURRENT_RUNTIME["createdAt"], "lastUpdatedAt": CURRENT_RUNTIME["lastUpdatedAt"],
            "status": "UPDATING"}, expected)
        for status in ("UPDATING", final_status):
            stub.add_response("get_agent_runtime", {**CURRENT_RUNTIME, "status": status},
                              {"agentRuntimeId": runtime_id, "agentRuntimeVersion": "2"})
        stub.activate()
        return api, runtime_id

    def test_new_code_keeps_the_current_configuration(self):
        api, runtime_id = self.stubbed("READY")
        self.assertEqual(updater.deploy(api, runtime_id, "b", "agent/new.zip", sleep=lambda s: None), "2")

    def test_a_failed_update_fails_the_job(self):
        api, runtime_id = self.stubbed("UPDATE_FAILED")
        with self.assertRaises(RuntimeError):
            updater.deploy(api, runtime_id, "b", "agent/new.zip", sleep=lambda s: None)


STUB_TERRAFORM = """#!/usr/bin/env bash
echo "terraform $*" >> "$STUB_LOG"
[[ "$*" == *"output -raw agent_runtime_id"* ]] && echo "search_agent_agent-AbCdE12345"
exit 0
"""
STUB_AWS = """#!/usr/bin/env bash
echo "aws $*" >> "$STUB_LOG"
[[ "$*" == *"get-caller-identity"* ]] && echo 123456789012
[[ "$*" == *"describe-log-groups"* ]] && echo "/aws/bedrock-agentcore/runtimes/search_agent_agent-AbCdE12345-DEFAULT"
exit 0
"""


class TeardownTests(unittest.TestCase):
    def run_teardown(self, extra_env=None):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            repo = tmp / "repo"
            (repo / "scripts").mkdir(parents=True)
            (repo / "terraform").mkdir()
            (repo / "scripts" / "teardown.sh").write_text((ROOT / "scripts" / "teardown.sh").read_text())
            for name, body in (("terraform", STUB_TERRAFORM), ("aws", STUB_AWS)):
                (tmp / name).write_text(body)
                (tmp / name).chmod(0o755)
            env = {"PATH": f"{tmp}:/usr/bin:/bin", "STUB_LOG": str(tmp / "log"), **(extra_env or {})}
            done = subprocess.run(["bash", "scripts/teardown.sh"], cwd=repo, env=env, input="\n",
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            built = sorted(p.name for p in (repo / "terraform").iterdir())
            return (tmp / "log").read_text(), built

    def test_teardown_destroys_then_removes_runtime_log_groups(self):
        log, built = self.run_teardown()
        self.assertIn("destroy -auto-approve", log)
        self.assertIn("delete-log-group --region us-east-1 --log-group-name /aws/bedrock-agentcore/runtimes/", log)
        self.assertLess(log.index(" destroy "), log.index("delete-log-group"))
        self.assertEqual(built, ["agent_build", "lambda_build"], "destroy needs the package directories")

    def test_no_repository_is_trusted_unless_the_operator_names_one(self):
        self.assertNotIn("github_repo", self.run_teardown()[0])
        self.assertIn("-var=github_repo=me/mine", self.run_teardown({"GITHUB_REPO": "me/mine"})[0])
        for script in ("provision.sh", "teardown.sh"):
            self.assertNotIn("Metafiziks", (ROOT / "scripts" / script).read_text())


class InfrastructureTests(unittest.TestCase):
    def setUp(self):
        self.tf = {p.name: p.read_text() for p in (ROOT / "terraform").glob("*.tf")}

    def test_no_bedrock_agents_classic_resources_or_calls_remain(self):
        text = "".join(self.tf.values())
        for gone in ("aws_bedrockagent_agent\"", "aws_bedrockagent_agent_alias", "bedrock:InvokeAgent\""):
            self.assertNotIn(gone, text)
        for path in (ROOT / "src").rglob("*.py"):
            self.assertNotIn(".invoke_agent(", path.read_text(), path)

    def test_public_read_is_limited_to_the_documents(self):
        policy = self.tf["main.tf"].split('"docs_public_read"')[1].split("resource ")[0]
        self.assertIn('"${aws_s3_bucket.docs.arn}/docs/*"', policy)
        self.assertNotIn('"${aws_s3_bucket.docs.arn}/*"', policy)


if __name__ == "__main__":
    unittest.main()
