#!/bin/bash
# Deploy AgentCore + RDS demo (two stacks)
# Usage: ./deploy.sh <DB_PASSWORD>
set -euo pipefail

REGION="us-east-1"
INFRA_STACK="agentcore-rds-infra"
AGENT_STACK="agentcore-rds-agent"
REPO_NAME="agentcore-rds-demo"
DB_PASSWORD="${1:?Usage: ./deploy.sh <DB_PASSWORD>}"
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
ECR_URI="${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com/${REPO_NAME}:latest"

echo "=== Step 1: Create ECR repo (if not exists) ==="
aws ecr describe-repositories --repository-names ${REPO_NAME} --region ${REGION} 2>/dev/null || \
  aws ecr create-repository --repository-name ${REPO_NAME} --region ${REGION}

echo "=== Step 2: Build arm64 image and push ==="
aws ecr get-login-password --region ${REGION} | docker login --username AWS --password-stdin ${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com
docker buildx build --platform linux/arm64 -t ${ECR_URI} --push ./agent/

echo "=== Step 3: Deploy infra stack (VPC + RDS) ==="
aws cloudformation deploy \
  --template-file template-infra.yaml \
  --stack-name ${INFRA_STACK} \
  --region ${REGION} \
  --parameter-overrides \
    DBPassword="${DB_PASSWORD}"

echo "Infra stack outputs:"
aws cloudformation describe-stacks \
  --stack-name ${INFRA_STACK} \
  --region ${REGION} \
  --query 'Stacks[0].Outputs' \
  --output table

echo ""
echo "=== Step 4: Deploy agent stack (IAM + AgentCore Runtime) ==="
aws cloudformation deploy \
  --template-file template-agent.yaml \
  --stack-name ${AGENT_STACK} \
  --region ${REGION} \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
    DBPassword="${DB_PASSWORD}" \
    ContainerUri="${ECR_URI}"

RUNTIME_ID=$(aws cloudformation describe-stacks --stack-name ${AGENT_STACK} --region ${REGION} \
  --query 'Stacks[0].Outputs[?OutputKey==`AgentCoreRuntimeId`].OutputValue' --output text)

echo ""
echo "=== Step 5: Wait for AgentCore Runtime and Endpoint to be READY ==="
while true; do
  STATUS=$(aws bedrock-agentcore-control get-agent-runtime \
    --agent-runtime-id "${RUNTIME_ID}" \
    --region ${REGION} \
    --query 'status' --output text 2>/dev/null || echo "UNKNOWN")
  echo "  Runtime status: ${STATUS}"
  if [ "${STATUS}" = "READY" ]; then
    break
  elif [ "${STATUS}" = "FAILED" ]; then
    echo "ERROR: AgentCore Runtime failed to create."
    exit 1
  fi
  sleep 10
done

# Runtime auto-creates a DEFAULT endpoint; wait for it
while true; do
  EP_STATUS=$(aws bedrock-agentcore-control list-agent-runtime-endpoints \
    --agent-runtime-id "${RUNTIME_ID}" \
    --region ${REGION} \
    --query 'runtimeEndpoints[0].status' --output text 2>/dev/null || echo "UNKNOWN")
  echo "  Endpoint status: ${EP_STATUS}"
  if [ "${EP_STATUS}" = "READY" ]; then
    break
  elif [ "${EP_STATUS}" = "FAILED" ]; then
    echo "ERROR: Endpoint failed to create."
    exit 1
  fi
  sleep 10
done

RUNTIME_ARN=$(aws cloudformation describe-stacks --stack-name ${AGENT_STACK} --region ${REGION} \
  --query 'Stacks[0].Outputs[?OutputKey==`AgentCoreRuntimeArn`].OutputValue' --output text)

echo ""
echo "=== Step 6: Cognito info ==="
COGNITO_POOL_ID=$(aws cloudformation describe-stacks --stack-name ${INFRA_STACK} --region ${REGION} \
  --query 'Stacks[0].Outputs[?OutputKey==`CognitoUserPoolId`].OutputValue' --output text)
COGNITO_CLIENT_ID=$(aws cloudformation describe-stacks --stack-name ${INFRA_STACK} --region ${REGION} \
  --query 'Stacks[0].Outputs[?OutputKey==`CognitoAppClientId`].OutputValue' --output text)
COGNITO_DOMAIN=$(aws cloudformation describe-stacks --stack-name ${INFRA_STACK} --region ${REGION} \
  --query 'Stacks[0].Outputs[?OutputKey==`CognitoDomain`].OutputValue' --output text)

echo "  User Pool ID: ${COGNITO_POOL_ID}"
echo "  App Client ID: ${COGNITO_CLIENT_ID}"
echo "  Domain: ${COGNITO_DOMAIN}"

# Create a test user if it doesn't exist
echo ""
echo "=== Step 7: Create test user (if not exists) ==="
aws cognito-idp admin-create-user \
  --user-pool-id "${COGNITO_POOL_ID}" \
  --username "testuser@example.com" \
  --user-attributes Name=email,Value=testuser@example.com Name=email_verified,Value=true \
  --message-action SUPPRESS \
  --region ${REGION} 2>/dev/null && echo "  Created testuser@example.com" || echo "  testuser@example.com already exists"

aws cognito-idp admin-set-user-password \
  --user-pool-id "${COGNITO_POOL_ID}" \
  --username "testuser@example.com" \
  --password "${DB_PASSWORD}" \
  --permanent \
  --region ${REGION} 2>/dev/null

echo ""
echo "=== Deploy complete ==="
echo "Runtime ID:     ${RUNTIME_ID}"
echo "Runtime ARN:    ${RUNTIME_ARN}"
echo "Cognito Pool:   ${COGNITO_POOL_ID}"
echo "Cognito Client: ${COGNITO_CLIENT_ID}"
echo "Test user:      testuser@example.com / ${DB_PASSWORD}"
echo ""
echo "Next step: inject test data with ./seed-db.sh <DB_PASSWORD>"
