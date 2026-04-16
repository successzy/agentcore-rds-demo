"""Lambda worker: invoke AgentCore once, return timing."""
import json, time, os, boto3

REGION = os.environ.get("AWS_REGION", "us-east-1")

def handler(event, context):
    runtime_arn = event["runtime_arn"]
    request_id = event["request_id"]
    prompt = event.get("prompt", "list all employees")

    client = boto3.client("bedrock-agentcore", region_name=REGION)
    session_id = f"lt-{int(time.time()*1000)}-{request_id:05d}-00000000000"
    payload = json.dumps({"prompt": prompt, "client_send_ts": time.time()}).encode()

    start = time.perf_counter()
    try:
        resp = client.invoke_agent_runtime(
            agentRuntimeArn=runtime_arn, runtimeSessionId=session_id, payload=payload,
        )
        latency_ms = (time.perf_counter() - start) * 1000
        return {"request_id": request_id, "status": resp.get("statusCode", 0),
                "latency_ms": round(latency_ms), "error": None}
    except Exception as e:
        latency_ms = (time.perf_counter() - start) * 1000
        return {"request_id": request_id, "status": 0,
                "latency_ms": round(latency_ms), "error": str(e)}
