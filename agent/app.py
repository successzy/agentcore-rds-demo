"""AgentCore Runtime agent: queries RDS MySQL, then streams an LLM summary via Bedrock converse_stream."""
import os
import json
import time
import pymysql
import boto3
from bedrock_agentcore.runtime import BedrockAgentCoreApp

CONTAINER_START = time.time()
CONTAINER_ID = f"{int(CONTAINER_START*1000)}-{os.getpid()}"
REQUEST_COUNT = 0
MODEL_ID = os.environ.get("MODEL_ID", "us.amazon.nova-lite-v1:0")

app = BedrockAgentCoreApp()
bedrock = boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "us-east-1"))

def get_connection():
    return pymysql.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ.get("DB_PORT", "3306")),
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database=os.environ["DB_NAME"],
        cursorclass=pymysql.cursors.DictCursor,
    )

def ensure_log_table(conn):
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS request_log (
                id INT AUTO_INCREMENT PRIMARY KEY,
                container_id VARCHAR(64),
                request_num INT,
                is_cold TINYINT,
                container_age_ms INT,
                client_send_ts DOUBLE,
                request_ts DOUBLE,
                db_connect_ms INT,
                query_ms INT,
                total_ms INT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
    conn.commit()

def log_request(conn, **kwargs):
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO request_log
                (container_id, request_num, is_cold, container_age_ms,
                 client_send_ts, request_ts, db_connect_ms, query_ms, total_ms)
            VALUES (%(container_id)s, %(request_num)s, %(is_cold)s,
                    %(container_age_ms)s, %(client_send_ts)s, %(request_ts)s,
                    %(db_connect_ms)s, %(query_ms)s, %(total_ms)s)
        """, kwargs)
    conn.commit()

@app.entrypoint
def handler(payload):
    global REQUEST_COUNT
    REQUEST_COUNT += 1
    request_start = time.time()
    container_age_ms = int((request_start - CONTAINER_START) * 1000)
    is_cold = REQUEST_COUNT == 1

    prompt = payload.get("prompt", "")
    client_send_ts = payload.get("client_send_ts", 0)

    # DB connect timing
    t0 = time.time()
    conn = get_connection()
    db_connect_ms = int((time.time() - t0) * 1000)

    ensure_log_table(conn)

    # Route and execute query
    if "list" in prompt.lower() or "show" in prompt.lower() or "查" in prompt.lower():
        sql = "SELECT * FROM employees"
    elif "count" in prompt.lower() or "数量" in prompt.lower():
        sql = "SELECT COUNT(*) as total FROM employees"
    elif "test" in prompt.lower() or "测试" in prompt.lower() or "ping" in prompt.lower():
        sql = "SELECT 1 as connected, NOW() as server_time"
    else:
        sql = "SELECT * FROM employees LIMIT 5"

    t1 = time.time()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            rows = cur.fetchall()
        query_ms = int((time.time() - t1) * 1000)
    except Exception as e:
        query_ms = int((time.time() - t1) * 1000)
        conn.close()
        yield {"type": "error", "message": str(e)}
        return

    total_ms = int((time.time() - request_start) * 1000)

    try:
        log_request(conn,
            container_id=CONTAINER_ID,
            request_num=REQUEST_COUNT,
            is_cold=1 if is_cold else 0,
            container_age_ms=container_age_ms,
            client_send_ts=client_send_ts or None,
            request_ts=request_start,
            db_connect_ms=db_connect_ms,
            query_ms=query_ms,
            total_ms=total_ms,
        )
    except Exception:
        pass

    conn.close()

    # --- Phase 1: emit DB result as first SSE event ---
    # Convert Decimal/date/datetime to JSON-safe types via json round-trip
    rows_safe = json.loads(json.dumps(rows, default=str))
    db_data = {"status": "success", "sql": sql, "data": rows_safe}
    yield {"type": "db_result", "data": db_data}

    # --- Phase 2: stream LLM summary via Bedrock converse_stream ---
    system_prompt = "你是一个数据库助手。根据以下查询结果回答用户问题。请用简洁的中文回答。"
    db_result_str = json.dumps(db_data, default=str)
    user_message = f"查询结果：{db_result_str}\n\n用户问题：{prompt}"

    try:
        response = bedrock.converse_stream(
            modelId=MODEL_ID,
            messages=[{"role": "user", "content": [{"text": user_message}]}],
            system=[{"text": system_prompt}],
        )
        for event in response["stream"]:
            if "contentBlockDelta" in event:
                delta = event["contentBlockDelta"]["delta"]
                if "text" in delta:
                    yield {"type": "llm_chunk", "text": delta["text"]}
            elif "messageStop" in event:
                yield {"type": "llm_done", "stopReason": event["messageStop"].get("stopReason", "")}
    except Exception as e:
        yield {"type": "llm_error", "message": str(e)}

if __name__ == "__main__":
    app.run()
