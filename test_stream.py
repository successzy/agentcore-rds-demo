#!/usr/bin/env python3
"""Test streaming response from AgentCore Runtime."""
import argparse
import base64
import json
import sys
import time

import boto3


def get_runtime_arn(region: str, stack_name: str = "agentcore-rds-agent") -> str:
    cf = boto3.client("cloudformation", region_name=region)
    resp = cf.describe_stacks(StackName=stack_name)
    for output in resp["Stacks"][0]["Outputs"]:
        if output["OutputKey"] == "AgentCoreRuntimeArn":
            return output["OutputValue"]
    raise RuntimeError("AgentCoreRuntimeArn not found in stack outputs")


def invoke_stream(runtime_arn: str, prompt: str, session_id: str, region: str):
    client = boto3.client("bedrock-agentcore", region_name=region)
    payload = json.dumps({"prompt": prompt, "client_send_ts": time.time()}).encode()

    print(f"Runtime ARN: {runtime_arn}")
    print(f"Session ID:  {session_id}")
    print(f"Prompt:      {prompt}")
    print("-" * 60)

    t0 = time.time()
    resp = client.invoke_agent_runtime(
        agentRuntimeArn=runtime_arn,
        runtimeSessionId=session_id,
        payload=payload,
        contentType="application/json",
        accept="text/event-stream",
    )

    status_code = resp.get("statusCode", "?")
    content_type = resp.get("contentType", "?")
    print(f"Status: {status_code}  Content-Type: {content_type}")
    print(f"First byte: {int((time.time() - t0) * 1000)}ms")
    print("-" * 60)

    body = resp["response"]
    buffer = ""
    llm_text = ""

    for chunk in body.iter_chunks():
        text = chunk.decode("utf-8", errors="replace")
        buffer += text

        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            line = line.strip()
            if not line:
                continue
            if line.startswith("data: "):
                data_str = line[6:]
                try:
                    event = json.loads(data_str)
                    # Handle double-encoded JSON (string instead of dict)
                    if isinstance(event, str):
                        try:
                            event = json.loads(event)
                        except (json.JSONDecodeError, TypeError):
                            print(f"  (raw str) {event[:200]}")
                            continue
                    event_type = event.get("type", "unknown")

                    if event_type == "db_result":
                        print(f"\n[DB Result] SQL: {event['data']['sql']}")
                        rows = event["data"]["data"]
                        print(f"  Rows: {len(rows)}")
                        for row in rows[:3]:
                            print(f"    {row}")
                        if len(rows) > 3:
                            print(f"    ... ({len(rows) - 3} more)")

                    elif event_type == "llm_chunk":
                        sys.stdout.write(event["text"])
                        sys.stdout.flush()
                        llm_text += event["text"]

                    elif event_type == "llm_done":
                        print(f"\n\n[LLM Done] stopReason={event.get('stopReason', '')}")

                    elif event_type == "llm_error":
                        print(f"\n[LLM Error] {event['message']}")

                    elif event_type == "error":
                        print(f"\n[Error] {event['message']}")

                    else:
                        print(f"\n[{event_type}] {data_str}")

                except json.JSONDecodeError:
                    print(f"  (raw) {data_str}")

    elapsed = int((time.time() - t0) * 1000)
    print(f"\n{'-' * 60}")
    print(f"Total: {elapsed}ms  LLM output: {len(llm_text)} chars")


def main():
    parser = argparse.ArgumentParser(description="Test AgentCore streaming")
    parser.add_argument("--prompt", default="list all employees", help="Prompt to send")
    parser.add_argument("--session", default=None, help="Session ID (auto-generated if omitted)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--stack", default="agentcore-rds-agent")
    args = parser.parse_args()

    session_id = args.session or f"stream-test-{int(time.time())}-00000000000000000"
    runtime_arn = get_runtime_arn(args.region, args.stack)
    invoke_stream(runtime_arn, args.prompt, session_id, args.region)


if __name__ == "__main__":
    main()
