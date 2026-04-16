"""Load test AgentCore Runtime with concurrent requests using threads + boto3.
Usage: python loadtest.py [CONCURRENCY] [TOTAL_REQUESTS]
"""
import sys
import time
import json
import base64
import statistics
from concurrent.futures import ThreadPoolExecutor, as_completed
import boto3

REGION = "us-east-1"
AGENT_STACK = "agentcore-rds-agent"

def get_runtime_arn():
    cf = boto3.client("cloudformation", region_name=REGION)
    resp = cf.describe_stacks(StackName=AGENT_STACK)
    for out in resp["Stacks"][0]["Outputs"]:
        if out["OutputKey"] == "AgentCoreRuntimeArn":
            return out["OutputValue"]
    raise RuntimeError("AgentCoreRuntimeArn not found")

def invoke(client, runtime_arn, prompt, request_id):
    session_id = f"loadtest-{int(time.time()*1000)}-{request_id:05d}-00000000000"
    payload_bytes = json.dumps({
        "prompt": prompt,
        "client_send_ts": time.time(),
    }).encode()
    start = time.perf_counter()
    try:
        resp = client.invoke_agent_runtime(
            agentRuntimeArn=runtime_arn,
            runtimeSessionId=session_id,
            payload=payload_bytes,
        )
        status = resp.get("statusCode", 0)
        latency = (time.perf_counter() - start) * 1000
        return {"id": request_id, "status": status, "latency_ms": latency, "error": None}
    except Exception as e:
        latency = (time.perf_counter() - start) * 1000
        return {"id": request_id, "status": 0, "latency_ms": latency, "error": str(e)}

def main():
    concurrency = int(sys.argv[1]) if len(sys.argv) > 1 else 100
    total = int(sys.argv[2]) if len(sys.argv) > 2 else 100

    runtime_arn = get_runtime_arn()
    prompt = "list all employees"

    # Each thread gets its own client to avoid connection pool contention
    clients = [boto3.client("bedrock-agentcore", region_name=REGION) for _ in range(concurrency)]

    print(f"Runtime ARN: {runtime_arn}")
    print(f"Concurrency: {concurrency}, Total requests: {total}")
    print()
    print("=== Starting load test ===")

    results = []
    wall_start = time.perf_counter()

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = []
        for i in range(total):
            client = clients[i % concurrency]
            futures.append(pool.submit(invoke, client, runtime_arn, prompt, i + 1))

        for f in as_completed(futures):
            r = f.result()
            results.append(r)
            mark = "OK" if r["status"] == 200 else f"FAIL({r['error']})"
            print(f"  #{r['id']:>3} {r['latency_ms']:>8.0f}ms {mark}")

    wall_time = (time.perf_counter() - wall_start) * 1000

    # Stats
    success = [r for r in results if r["status"] == 200]
    failed = [r for r in results if r["status"] != 200]
    latencies = sorted(r["latency_ms"] for r in results)

    n = len(latencies)
    print()
    print("=== Results ===")
    print(f"Total requests: {total}")
    print(f"Success:        {len(success)}")
    print(f"Failed:         {len(failed)}")
    print(f"Wall time:      {wall_time:.0f}ms")
    print()
    print("Latency (ms):")
    print(f"  Min: {latencies[0]:.0f}")
    print(f"  Avg: {statistics.mean(latencies):.0f}")
    print(f"  P50: {latencies[int(n * 0.50)]:.0f}")
    print(f"  P90: {latencies[int(n * 0.90)]:.0f}")
    print(f"  P99: {latencies[int(n * 0.99)]:.0f}")
    print(f"  Max: {latencies[-1]:.0f}")
    print()
    print(f"Throughput: {total / wall_time * 1000:.2f} req/s")

    if failed:
        print()
        print("=== Failed requests ===")
        for r in failed:
            print(f"  #{r['id']}: {r['error']}")

if __name__ == "__main__":
    main()
