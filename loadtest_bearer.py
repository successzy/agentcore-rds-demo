#!/usr/bin/env python3
"""Load test AgentCore Runtime via HTTPS + Bearer Token (Cognito JWT).
Simulates browser-side access with SSE streaming.

Usage: TEST_PASSWORD=xxx python loadtest_bearer.py [CONCURRENCY] [ROUNDS]
"""
import os, sys, time, json, statistics
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.request import Request, urlopen
from urllib.parse import quote
from urllib.error import HTTPError
import boto3

REGION = "us-east-1"
INFRA_STACK = "agentcore-rds-infra"
AGENT_STACK = "agentcore-rds-agent"
ENDPOINT = f"https://bedrock-agentcore.{REGION}.amazonaws.com"


def get_stack_output(stack, key):
    cf = boto3.client("cloudformation", region_name=REGION)
    resp = cf.describe_stacks(StackName=stack)
    for out in resp["Stacks"][0]["Outputs"]:
        if out["OutputKey"] == key:
            return out["OutputValue"]
    raise RuntimeError(f"{key} not found in {stack}")


def get_cognito_token(pool_id, client_id, username, password):
    cognito = boto3.client("cognito-idp", region_name=REGION)
    resp = cognito.initiate_auth(
        ClientId=client_id,
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": username, "PASSWORD": password},
    )
    return resp["AuthenticationResult"]["IdToken"]


def invoke_bearer(runtime_arn, session_id, prompt, id_token):
    """Call AgentCore via HTTPS + Bearer token, read full SSE response."""
    encoded_arn = quote(runtime_arn, safe="")
    url = f"{ENDPOINT}/runtimes/{encoded_arn}/invocations"
    payload = json.dumps({"prompt": prompt, "client_send_ts": time.time()}).encode()

    req = Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "text/event-stream")
    req.add_header("Authorization", f"Bearer {id_token}")
    req.add_header("x-amzn-bedrock-agentcore-runtime-session-id", session_id)

    start = time.perf_counter()
    first_byte_ms = None
    llm_chars = 0
    chunks = 0

    try:
        resp = urlopen(req, timeout=30)
        first_byte_ms = (time.perf_counter() - start) * 1000

        body = resp.read().decode("utf-8")
        for line in body.split("\n"):
            line = line.strip()
            if not line.startswith("data: "):
                continue
            try:
                event = json.loads(line[6:])
                if isinstance(event, str):
                    event = json.loads(event)
                if event.get("type") == "llm_chunk":
                    llm_chars += len(event.get("text", ""))
                    chunks += 1
            except (json.JSONDecodeError, TypeError):
                pass

        total_ms = (time.perf_counter() - start) * 1000
        return {
            "status": resp.status,
            "first_byte_ms": first_byte_ms,
            "total_ms": total_ms,
            "llm_chars": llm_chars,
            "chunks": chunks,
            "error": None,
        }
    except HTTPError as e:
        total_ms = (time.perf_counter() - start) * 1000
        return {
            "status": e.code,
            "first_byte_ms": first_byte_ms,
            "total_ms": total_ms,
            "llm_chars": 0,
            "chunks": 0,
            "error": f"HTTP {e.code}: {e.read().decode()[:100]}",
        }
    except Exception as e:
        total_ms = (time.perf_counter() - start) * 1000
        return {
            "status": 0,
            "first_byte_ms": first_byte_ms,
            "total_ms": total_ms,
            "llm_chars": 0,
            "chunks": 0,
            "error": str(e)[:100],
        }


def print_stats(results, metric="total_ms"):
    ok = [r for r in results if not r.get("error")]
    fail = [r for r in results if r.get("error")]
    lats = sorted(r[metric] for r in ok if r.get(metric) is not None) if ok else [0]
    n = len(lats)
    pct = lambda p: lats[min(int(n * p), n - 1)]
    print(f"  Success: {len(ok)}  Failed: {len(fail)}")
    if fail:
        for r in fail[:3]:
            print(f"    Error: {r['error']}")
    print(f"  {metric}: Min={lats[0]:.0f}  Avg={statistics.mean(lats):.0f}  P50={pct(.5):.0f}  P90={pct(.9):.0f}  Max={lats[-1]:.0f}")


def main():
    concurrency = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    rounds = int(sys.argv[2]) if len(sys.argv) > 2 else 2
    username = os.environ.get("TEST_USERNAME", "testuser@example.com")
    password = os.environ.get("TEST_PASSWORD")
    if not password:
        print("ERROR: Set TEST_PASSWORD environment variable (e.g. export TEST_PASSWORD=xxx)")
        sys.exit(1)
    prompt = "list all employees"

    # Get config
    runtime_arn = get_stack_output(AGENT_STACK, "AgentCoreRuntimeArn")
    client_id = get_stack_output(INFRA_STACK, "CognitoAppClientId")
    pool_id = get_stack_output(INFRA_STACK, "CognitoUserPoolId")

    print("=== Config ===")
    print(f"  Runtime ARN: {runtime_arn}")
    print(f"  Cognito Pool: {pool_id}")
    print(f"  Concurrency: {concurrency}, Rounds: {rounds}")
    print(f"  Auth: Bearer Token (Cognito JWT)")

    # Login once — all concurrent users share the same token
    print("\nLogging in to Cognito...")
    id_token = get_cognito_token(pool_id, client_id, username, password)
    print(f"  Token OK (length={len(id_token)})")

    # Fixed session IDs per user
    ts = int(time.time() * 1000)
    session_ids = [f"bearer-{ts}-{i:05d}-00000000000000000" for i in range(concurrency)]

    for rnd in range(1, rounds + 1):
        print(f"\n=== Round {rnd} ===")
        results = []
        wall_start = time.perf_counter()

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {}
            for i in range(concurrency):
                f = pool.submit(invoke_bearer, runtime_arn, session_ids[i], prompt, id_token)
                futures[f] = i
            for f in as_completed(futures):
                i = futures[f]
                r = f.result()
                r["user"] = i
                results.append(r)
                if not r.get("error"):
                    print(f"  user={i:>2}  first_byte={r['first_byte_ms']:>7.0f}ms  total={r['total_ms']:>7.0f}ms  llm={r['llm_chars']}chars  OK")
                else:
                    print(f"  user={i:>2}  total={r['total_ms']:>7.0f}ms  FAIL({r['error'][:60]})")

        wall_ms = (time.perf_counter() - wall_start) * 1000
        print(f"  Wall: {wall_ms:.0f}ms")
        print_stats(results, "first_byte_ms")
        print_stats(results, "total_ms")

        if rnd < rounds:
            print("\n--- waiting 3s before next round ---")
            time.sleep(3)


if __name__ == "__main__":
    main()
