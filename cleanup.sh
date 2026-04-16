#!/bin/bash
# Clean up all resources (agent stack first, then infra stack)
# Usage: ./cleanup.sh
set -euo pipefail

REGION="us-east-1"
INFRA_STACK="agentcore-rds-infra"
AGENT_STACK="agentcore-rds-agent"

echo "=== Deleting seed Lambda ==="
aws lambda delete-function --function-name agentcore-rds-seed --region ${REGION} 2>/dev/null || true
aws iam detach-role-policy --role-name agentcore-rds-seed-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole 2>/dev/null || true
aws iam delete-role --role-name agentcore-rds-seed-role 2>/dev/null || true

echo "=== Deleting AgentCore Endpoint and Runtime ==="
RUNTIME_ID=$(aws cloudformation describe-stacks --stack-name ${AGENT_STACK} --region ${REGION} \
  --query 'Stacks[0].Outputs[?OutputKey==`AgentCoreRuntimeId`].OutputValue' --output text 2>/dev/null || true)
if [ -n "${RUNTIME_ID}" ] && [ "${RUNTIME_ID}" != "None" ]; then
  # Delete endpoints first
  EP_IDS=$(aws bedrock-agentcore-control list-agent-runtime-endpoints \
    --agent-runtime-id "${RUNTIME_ID}" --region ${REGION} \
    --query 'runtimeEndpoints[*].endpointId' --output text 2>/dev/null || true)
  for EP_ID in ${EP_IDS}; do
    echo "  Deleting endpoint ${EP_ID}..."
    aws bedrock-agentcore-control delete-agent-runtime-endpoint \
      --agent-runtime-id "${RUNTIME_ID}" \
      --runtime-endpoint-id "${EP_ID}" \
      --region ${REGION} 2>/dev/null || true
  done
  if [ -n "${EP_IDS}" ]; then
    echo "  Waiting for endpoints to be deleted..."
    sleep 30
  fi

  # Delete the Runtime itself
  echo "  Deleting AgentCore Runtime ${RUNTIME_ID}..."
  aws bedrock-agentcore-control delete-agent-runtime \
    --agent-runtime-id "${RUNTIME_ID}" \
    --region ${REGION} 2>/dev/null || true

  # Wait for Runtime ENIs to be released
  echo "  Waiting for Runtime ENIs to be released..."
  VPC_ID=$(aws cloudformation describe-stacks --stack-name ${INFRA_STACK} --region ${REGION} \
    --query 'Stacks[0].Outputs[?OutputKey==`VpcId`].OutputValue' --output text 2>/dev/null || true)
  if [ -n "${VPC_ID}" ] && [ "${VPC_ID}" != "None" ]; then
    for i in $(seq 1 30); do
      ENI_COUNT=$(aws ec2 describe-network-interfaces \
        --filters "Name=vpc-id,Values=${VPC_ID}" "Name=interface-type,Values=agentic_ai" \
        --region ${REGION} --query 'length(NetworkInterfaces)' --output text 2>/dev/null || echo "0")
      if [ "${ENI_COUNT}" = "0" ]; then
        echo "  All AgentCore ENIs released."
        break
      fi
      echo "  Still ${ENI_COUNT} ENI(s) remaining, waiting... (${i}/30)"
      sleep 10
    done
  fi
fi

echo "=== Deleting agent stack ==="
aws cloudformation delete-stack --stack-name ${AGENT_STACK} --region ${REGION} 2>/dev/null || true
echo "Waiting for agent stack deletion..."
aws cloudformation wait stack-delete-complete --stack-name ${AGENT_STACK} --region ${REGION} 2>/dev/null || true

echo "=== Deleting infra stack ==="
aws cloudformation delete-stack --stack-name ${INFRA_STACK} --region ${REGION} 2>/dev/null || true
echo "Waiting for infra stack deletion..."
aws cloudformation wait stack-delete-complete --stack-name ${INFRA_STACK} --region ${REGION} 2>/dev/null || true

echo "=== Deleting ECR images ==="
aws ecr batch-delete-image --repository-name agentcore-rds-demo \
  --image-ids imageTag=latest --region ${REGION} 2>/dev/null || true

echo "=== Done. All resources cleaned up. ==="
