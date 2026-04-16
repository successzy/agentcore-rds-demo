"""Local orchestrator: fan-out N Lambda workers concurrently, collect results."""
import sys, json, time, statistics
from concurrent.futures import ThreadPoolExecutor, as_completed
import boto3

REGION = "us-east-1"
AGENT_STACK = "agentcore-rds-agent"
WORKER_FN = "agentcore-loadtest-worker"

def get_runtime_arn():
    cf = boto3.client("cloudformation", region_name=REGION)
    resp = cf.describe_stacks(StackName=AGENT_STACK)
    for out in resp["Stacks"][0]["Outputs"]:
        if out["OutputKey"] == "AgentCoreRuntimeArn":
            return out["OutputValue"]
    raise RuntimeError("AgentCoreRuntimeArn not found")

def invoke_worker(client, runtime_arn, request_id, prompt):
    """Invoke one Lambda worker synchronously (RequestResponse)."""
    payload = json.dumps({"runtime_arn": runtime_arn, "request_id": request_id, "prompt": prompt})
    start = time.perf_counter()
    resp = client.invoke(FunctionName=WORKER_FN, InvocationType="RequestResponse", Payload=payload)
    e2e_ms = (time.perf_counter() - start) * 1000
    body = json.loads(resp["Payload"].read())

    # body is the worker return value; e2e includes Lambda overhead
    if isinstance(body, dict) and "error" not in body.get("errorType", ""):
        body["e2e_ms"] = round(e2e_ms)
        return body
    return {"request_id": request_id, "status": 0, "latency_ms": 0,
            "e2e_ms": round(e2e_ms), "error": str(body)}

def main():
    concurrency = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    total = int(sys.argv[2]) if len(sys.argv) > 2 else 20
    prompt = sys.argv[3] if len(sys.argv) > 3 else "list all employees"

    runtime_arn = get_runtime_arn()
    # Each thread gets its own Lambda client
    clients = [boto3.client("lambda", region_name=REGION) for _ in range(concurrency)]

    print(f"Runtime ARN:  {runtime_arn}")
    print(f"Worker:       {WORKER_FN}")
    print(f"Concurrency:  {concurrency}, Total: {total}")
    print()

    results = []
    wall_start = time.perf_counter()

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = []
        for i in range(total):
            c = clients[i % concurrency]
            futures.append(pool.submit(invoke_worker, c, runtime_arn, i + 1, prompt))
        for f in as_completed(futures):
            r = f.result()
            results.append(r)
            rid = r.get("request_id", "?")
            lat = r.get("latency_ms", 0)
            e2e = r.get("e2e_ms", 0)
            err = r.get("error")
            mark = "OK" if not err else f"FAIL({err[:60]})"
            print(f"  #{rid:>3}  agent={lat:>6}ms  e2e={e2e:>6}ms  {mark}")

    wall_ms = (time.perf_counter() - wall_start) * 1000

    ok = [r for r in results if not r.get("error")]
    fail = [r for r in results if r.get("error")]
    lats = sorted(r["latency_ms"] for r in ok) if ok else [0]
    e2es = sorted(r["e2e_ms"] for r in ok) if ok else [0]
    n = len(lats)

    def pct(arr, p):
        return arr[min(int(len(arr) * p), len(arr) - 1)]

    print(f"\n=== Results ===")
    print(f"Total: {total}  Success: {len(ok)}  Failed: {len(fail)}  Wall: {wall_ms:.0f}ms")
    print(f"\nAgentCore latency (worker-measured, ms):")
    print(f"  Min: {lats[0]}  Avg: {round(statistics.mean(lats))}  P50: {pct(lats,.5)}  P90: {pct(lats,.9)}  P99: {pct(lats,.99)}  Max: {lats[-1]}")
    print(f"\nEnd-to-end latency (incl Lambda overhead, ms):")
    print(f"  Min: {e2es[0]}  Avg: {round(statistics.mean(e2es))}  P50: {pct(e2es,.5)}  P90: {pct(e2es,.9)}  P99: {pct(e2es,.99)}  Max: {e2es[-1]}")
    print(f"\nThroughput: {total / wall_ms * 1000:.2f} req/s")

    if fail:
        print(f"\n=== Failed ===")
        for r in fail:
            print(f"  #{r.get('request_id','?')}: {r.get('error','')[:120]}")

if __name__ == "__main__":
    main()
