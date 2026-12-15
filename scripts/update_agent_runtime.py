#!/usr/bin/env python3
"""
Point an existing AgentCore Runtime at a new code package (used by CI, which has no
Terraform state). The DEFAULT endpoint moves to the new version automatically.

UpdateAgentRuntime replaces the configuration, so every current setting is sent back.
"""
from __future__ import annotations

import argparse
import copy
import sys
import time

CARRIED_OVER = (
    "roleArn",
    "networkConfiguration",
    "description",
    "authorizerConfiguration",
    "requestHeaderConfiguration",
    "protocolConfiguration",
    "lifecycleConfiguration",
    "environmentVariables",
    "filesystemConfigurations",
    "platformVersion",
)


def update_request(current: dict, runtime_id: str, bucket: str, key: str) -> dict:
    request = {name: current[name] for name in CARRIED_OVER if current.get(name)}
    artifact = copy.deepcopy(current["agentRuntimeArtifact"])
    artifact["codeConfiguration"]["code"] = {"s3": {"bucket": bucket, "prefix": key}}
    request["agentRuntimeArtifact"] = artifact
    request["agentRuntimeId"] = runtime_id
    return request


def deploy(client, runtime_id: str, bucket: str, key: str, timeout: float = 600, sleep=time.sleep) -> str:
    current = client.get_agent_runtime(agentRuntimeId=runtime_id)
    updated = client.update_agent_runtime(**update_request(current, runtime_id, bucket, key))
    version = updated["agentRuntimeVersion"]
    waited = 0.0
    while True:
        state = client.get_agent_runtime(agentRuntimeId=runtime_id, agentRuntimeVersion=version)
        status = state["status"]
        if status == "READY":
            return version
        if status.endswith("FAILED"):
            raise RuntimeError(f"version {version} {status}: {state.get('failureReason', 'no reason given')}")
        if waited >= timeout:
            raise RuntimeError(f"version {version} still {status} after {timeout:.0f}s")
        sleep(5)
        waited += 5


def main() -> None:
    import boto3

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-id", required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--key", required=True)
    args = parser.parse_args()
    try:
        version = deploy(boto3.client("bedrock-agentcore-control"), args.runtime_id, args.bucket, args.key)
    except RuntimeError as exc:
        sys.exit(f"ERROR: {exc}")
    print(f"✓ Agent runtime {args.runtime_id} is READY on version {version}")


if __name__ == "__main__":
    main()
