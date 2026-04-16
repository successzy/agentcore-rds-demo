"""Load test AgentCore Runtime: 2 rounds with session reuse.
Each "user" keeps a fixed session ID across rounds to test microVM reuse.
Usage: python loadtest2.py [CONCURRENCY]
"""
import sys, time, json, statistics
from concurrent.futures import ThreadPoolExecutor, as_completed
import boto3

REGION = "us-east-1"
AGENT_STACK = "agentcore-rds-agent"
ROUNDS = 2

def get_runtime_arn():
    cf = boto3.client("cloudformation", region_name=REGION)
    resp = cf.describe_stacks(StackName=AGENT_STACK)
    for out in resp["Stacks"][0]["Outputs"]:
        if out["OutputKey"] == "AgentCoreRuntimeArn":
            return out["OutputValue"]
    raise RuntimeError("AgentCoreRuntimeArn not found")

def invoke(client, runtime_arn, session_id, prompt):
    payload = json.dumps({"prompt": prompt, "client_send_ts": time.time()}).encode()
    start = time.perf_counter()
    try:
        resp = client.invoke_agent_runtime(
            agentRuntimeArn=runtime_arn, runtimeSessionId=session_id, payload=payload,
        )
        latency = (time.perf_counter() - start) * 1000
        return {"status": resp.get("statusCode", 0), "latency_ms": latency, "error": None}
    except Exception as e:
        latency = (time.perf_counter() - start) * 1000
        return {"status": 0, "latency_ms": latency, "error": str(e)}

def print_stats(results):
    ok = [r for r in results if not r.get("error")]
    fail = [r for r in results if r.get("error")]
    lats = sorted(r["latency_ms"] for r in ok) if ok else [0]
    n = len(lats)
    pct = lambda p: lats[min(int(n * p), n - 1)]
    print(f"  Success: {len(ok)}  Failed: {len(fail)}")
    print(f"  Min: {lats[0]:.0f}  Avg: {statistics.mean(lats):.0f}  P50: {pct(.5):.0f}  P90: {pct(.9):.0f}  Max: {lats[-1]:.0f}")

def main():
    concurrency = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    runtime_arn = get_runtime_arn()
    prompt = "list all employees"

    # Fixed session IDs per user — reused across rounds
    ts = int(time.time() * 1000)
    session_ids = [f"user-{ts}-{i:05d}-00000000000000000" for i in range(concurrency)]
    clients = [boto3.client("bedrock-agentcore", region_name=REGION) for _ in range(concurrency)]

    print(f"Runtime ARN: {runtime_arn}")
    print(f"Users: {concurrency}, Rounds: {ROUNDS}")
    print()

    for rnd in range(1, ROUNDS + 1):
        print(f"=== Round {rnd} ===")
        results = []
        wall_start = time.perf_counter()

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {}
            for i in range(concurrency):
                f = pool.submit(invoke, clients[i], runtime_arn, session_ids[i], prompt)
                futures[f] = i
            for f in as_completed(futures):
                i = futures[f]
                r = f.result()
                r["user"] = i
                results.append(r)
                mark = "OK" if not r.get("error") else f"FAIL({r['error'][:60]})"
                print(f"  user={i:>2}  {r['latency_ms']:>8.0f}ms  {mark}")

        wall_ms = (time.perf_counter() - wall_start) * 1000
        print(f"  Wall: {wall_ms:.0f}ms")
        print_stats(results)
        print()

        if rnd < ROUNDS:
            print("--- waiting 3s before next round ---\n")
            time.sleep(3)

if __name__ == "__main__":
    main()
