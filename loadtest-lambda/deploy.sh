#!/bin/bash
# Deploy load test worker Lambda
set -euo pipefail

REGION="us-east-1"
STACK_NAME="agentcore-loadtest"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

echo "=== Deploying load test stack ==="
aws cloudformation deploy \
  --template-file "${SCRIPT_DIR}/template.yaml" \
  --stack-name "${STACK_NAME}" \
  --capabilities CAPABILITY_NAMED_IAM \
  --region "${REGION}"

echo "=== Uploading worker code ==="
cd "${SCRIPT_DIR}"
zip -j /tmp/loadtest-worker.zip worker.py
aws lambda update-function-code \
  --function-name agentcore-loadtest-worker \
  --zip-file fileb:///tmp/loadtest-worker.zip \
  --region "${REGION}" \
  --no-cli-pager

echo "=== Done ==="
aws lambda get-function --function-name agentcore-loadtest-worker \
  --region "${REGION}" --query 'Configuration.[FunctionName,Runtime,MemorySize,Timeout]' --output table
