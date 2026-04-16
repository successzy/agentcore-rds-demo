#!/bin/bash
# Test AgentCore Runtime by invoking it
# Usage: ./test.sh
set -euo pipefail

REGION="us-east-1"
AGENT_STACK="agentcore-rds-agent"

RUNTIME_ARN=$(aws cloudformation describe-stacks --stack-name ${AGENT_STACK} --region ${REGION} \
  --query 'Stacks[0].Outputs[?OutputKey==`AgentCoreRuntimeArn`].OutputValue' --output text)

echo "AgentCore Runtime ARN: ${RUNTIME_ARN}"

echo ""
echo "=== Test 1: Connectivity test ==="
SESSION_ID="test-session-$(date +%s)-00000000000000000"
PAYLOAD=$(echo -n '{"prompt": "test connection"}' | base64)
time aws bedrock-agentcore invoke-agent-runtime \
  --agent-runtime-arn "${RUNTIME_ARN}" \
  --runtime-session-id "${SESSION_ID}" \
  --payload "${PAYLOAD}" \
  --region ${REGION} \
  /tmp/agentcore-test1.json 2>&1 || true
cat /tmp/agentcore-test1.json 2>/dev/null | python3 -m json.tool || true

echo ""
echo "=== Test 2: List all employees ==="
SESSION_ID2="test-session-$(date +%s)-00000000000000001"
PAYLOAD2=$(echo -n '{"prompt": "list all employees"}' | base64)
time aws bedrock-agentcore invoke-agent-runtime \
  --agent-runtime-arn "${RUNTIME_ARN}" \
  --runtime-session-id "${SESSION_ID2}" \
  --payload "${PAYLOAD2}" \
  --region ${REGION} \
  /tmp/agentcore-test2.json 2>&1 || true
cat /tmp/agentcore-test2.json 2>/dev/null | python3 -m json.tool || true

echo ""
echo "=== Test 3: Count employees ==="
SESSION_ID3="test-session-$(date +%s)-00000000000000002"
PAYLOAD3=$(echo -n '{"prompt": "count"}' | base64)
time aws bedrock-agentcore invoke-agent-runtime \
  --agent-runtime-arn "${RUNTIME_ARN}" \
  --runtime-session-id "${SESSION_ID3}" \
  --payload "${PAYLOAD3}" \
  --region ${REGION} \
  /tmp/agentcore-test3.json 2>&1 || true
cat /tmp/agentcore-test3.json 2>/dev/null | python3 -m json.tool || true
