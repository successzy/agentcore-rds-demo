#!/bin/bash
# Load test AgentCore Runtime with concurrent requests
# Usage: ./loadtest.sh [CONCURRENCY] [TOTAL_REQUESTS]
set -euo pipefail

REGION="us-east-1"
AGENT_STACK="agentcore-rds-agent"
CONCURRENCY="${1:-100}"
TOTAL="${2:-100}"

RUNTIME_ARN=$(aws cloudformation describe-stacks --stack-name ${AGENT_STACK} --region ${REGION} \
  --query 'Stacks[0].Outputs[?OutputKey==`AgentCoreRuntimeArn`].OutputValue' --output text)

PAYLOAD=$(echo -n '{"prompt": "list all employees"}' | base64)
RESULTS_DIR=$(mktemp -d)

echo "Runtime ARN: ${RUNTIME_ARN}"
echo "Concurrency: ${CONCURRENCY}, Total requests: ${TOTAL}"
echo "Results dir: ${RESULTS_DIR}"
echo ""
echo "=== Starting load test ==="

START_TIME=$(date +%s%3N)
RUNNING=0
SENT=0

for i in $(seq 1 ${TOTAL}); do
  SESSION_ID="loadtest-$(date +%s%N)-$(printf '%05d' $i)"
  (
    REQ_START=$(date +%s%3N)
    aws bedrock-agentcore invoke-agent-runtime \
      --agent-runtime-arn "${RUNTIME_ARN}" \
      --runtime-session-id "${SESSION_ID}" \
      --payload "${PAYLOAD}" \
      --region ${REGION} \
      /dev/null 2>/dev/null
    STATUS=$?
    REQ_END=$(date +%s%3N)
    LATENCY=$((REQ_END - REQ_START))
    echo "${i},${STATUS},${LATENCY}" > "${RESULTS_DIR}/${i}.csv"
  ) &

  RUNNING=$((RUNNING + 1))
  SENT=$((SENT + 1))

  # Throttle to CONCURRENCY
  if [ ${RUNNING} -ge ${CONCURRENCY} ]; then
    wait -n 2>/dev/null || true
    RUNNING=$((RUNNING - 1))
  fi
done

# Wait for all remaining
wait
END_TIME=$(date +%s%3N)
TOTAL_TIME=$((END_TIME - START_TIME))

# Aggregate results
echo ""
echo "=== Results ==="
SUCCESS=0
FAILED=0
LATENCIES=""

for f in ${RESULTS_DIR}/*.csv; do
  LINE=$(cat "$f")
  STATUS=$(echo "$LINE" | cut -d',' -f2)
  LATENCY=$(echo "$LINE" | cut -d',' -f3)
  if [ "${STATUS}" = "0" ]; then
    SUCCESS=$((SUCCESS + 1))
  else
    FAILED=$((FAILED + 1))
  fi
  LATENCIES="${LATENCIES} ${LATENCY}"
done

# Calculate stats
SORTED=$(echo ${LATENCIES} | tr ' ' '\n' | sort -n)
COUNT=$(echo "${SORTED}" | wc -l)
MIN=$(echo "${SORTED}" | head -1)
MAX=$(echo "${SORTED}" | tail -1)
P50=$(echo "${SORTED}" | sed -n "$((COUNT * 50 / 100))p")
P90=$(echo "${SORTED}" | sed -n "$((COUNT * 90 / 100))p")
P99=$(echo "${SORTED}" | sed -n "$((COUNT * 99 / 100))p")
AVG=$(echo "${SORTED}" | awk '{sum+=$1} END {printf "%.0f", sum/NR}')

echo "Total requests: ${TOTAL}"
echo "Success:        ${SUCCESS}"
echo "Failed:         ${FAILED}"
echo "Total time:     ${TOTAL_TIME}ms"
echo ""
echo "Latency (ms):"
echo "  Min: ${MIN}"
echo "  Avg: ${AVG}"
echo "  P50: ${P50}"
echo "  P90: ${P90}"
echo "  P99: ${P99}"
echo "  Max: ${MAX}"
echo ""
echo "Throughput: $(echo "scale=2; ${TOTAL} * 1000 / ${TOTAL_TIME}" | bc) req/s"

# Cleanup
rm -rf ${RESULTS_DIR}
