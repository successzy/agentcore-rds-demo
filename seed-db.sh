#!/bin/bash
# Seed RDS with test data via a temporary EC2 instance or Lambda.
# Since RDS is in private subnet, we use a Lambda function to inject data.
# Usage: ./seed-db.sh <DB_PASSWORD>
set -euo pipefail

REGION="us-east-1"
INFRA_STACK="agentcore-rds-infra"
DB_PASSWORD="${1:?Usage: ./seed-db.sh <DB_PASSWORD>}"

# Get stack outputs
DB_HOST=$(aws cloudformation describe-stacks --stack-name ${INFRA_STACK} --region ${REGION} \
  --query 'Stacks[0].Outputs[?OutputKey==`RDSEndpoint`].OutputValue' --output text)
VPC_ID=$(aws cloudformation describe-stacks --stack-name ${INFRA_STACK} --region ${REGION} \
  --query 'Stacks[0].Outputs[?OutputKey==`VpcId`].OutputValue' --output text)

# Get private subnet and AgentCore SG (reuse for Lambda)
PRIVATE_SUBNET_A=$(aws ec2 describe-subnets --filters "Name=vpc-id,Values=${VPC_ID}" "Name=tag:Name,Values=private-subnet-a" \
  --region ${REGION} --query 'Subnets[0].SubnetId' --output text)
AGENTCORE_SG=$(aws ec2 describe-security-groups --filters "Name=vpc-id,Values=${VPC_ID}" "Name=group-name,Values=*AgentCore*" \
  --region ${REGION} --query 'SecurityGroups[0].GroupId' --output text)

echo "DB_HOST: ${DB_HOST}"
echo "Subnet: ${PRIVATE_SUBNET_A}, SG: ${AGENTCORE_SG}"

# Create inline Lambda to seed data
FUNC_NAME="agentcore-rds-seed"
ROLE_NAME="agentcore-rds-seed-role"

# Create IAM role for Lambda
TRUST='{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
ROLE_ARN=$(aws iam create-role --role-name ${ROLE_NAME} --assume-role-policy-document "${TRUST}" \
  --query 'Role.Arn' --output text 2>/dev/null || \
  aws iam get-role --role-name ${ROLE_NAME} --query 'Role.Arn' --output text)

aws iam attach-role-policy --role-name ${ROLE_NAME} \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole 2>/dev/null || true

echo "Waiting for IAM role propagation..."
sleep 10

# Create Lambda zip
TMPDIR=$(mktemp -d)
cat > ${TMPDIR}/lambda_function.py << 'PYEOF'
import json
import os
import pymysql

def handler(event, context):
    conn = pymysql.connect(
        host=os.environ['DB_HOST'],
        user='admin',
        password=os.environ['DB_PASSWORD'],
        database='demodb',
        cursorclass=pymysql.cursors.DictCursor
    )
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS employees (
                id INT AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(100),
                department VARCHAR(100),
                salary DECIMAL(10,2),
                hire_date DATE
            )
        """)
        cur.execute("SELECT COUNT(*) as cnt FROM employees")
        if cur.fetchone()['cnt'] == 0:
            cur.executemany(
                "INSERT INTO employees (name, department, salary, hire_date) VALUES (%s,%s,%s,%s)",
                [
                    ('Alice', 'Engineering', 120000, '2023-01-15'),
                    ('Bob', 'Marketing', 85000, '2023-03-20'),
                    ('Charlie', 'Engineering', 110000, '2023-06-01'),
                    ('Diana', 'Sales', 95000, '2024-01-10'),
                    ('Eve', 'Engineering', 130000, '2022-11-05'),
                ]
            )
        conn.commit()
        cur.execute("SELECT * FROM employees")
        rows = cur.fetchall()
    conn.close()
    return {"statusCode": 200, "body": json.dumps(rows, default=str)}
PYEOF

# Add pymysql as a layer — use a public layer or bundle it
pip install pymysql -t ${TMPDIR}/ -q
cd ${TMPDIR} && zip -r9 /tmp/seed.zip . -q
cd -

# Create or update Lambda
aws lambda create-function \
  --function-name ${FUNC_NAME} \
  --runtime python3.12 \
  --handler lambda_function.handler \
  --role ${ROLE_ARN} \
  --zip-file fileb:///tmp/seed.zip \
  --timeout 30 \
  --vpc-config SubnetIds=${PRIVATE_SUBNET_A},SecurityGroupIds=${AGENTCORE_SG} \
  --environment "Variables={DB_HOST=${DB_HOST},DB_PASSWORD=${DB_PASSWORD}}" \
  --region ${REGION} 2>/dev/null || \
aws lambda update-function-code \
  --function-name ${FUNC_NAME} \
  --zip-file fileb:///tmp/seed.zip \
  --region ${REGION}

echo "Waiting for Lambda to be active..."
aws lambda wait function-active-v2 --function-name ${FUNC_NAME} --region ${REGION}

echo "=== Invoking seed Lambda ==="
aws lambda invoke \
  --function-name ${FUNC_NAME} \
  --region ${REGION} \
  --payload '{}' \
  /tmp/seed-output.json

echo "Seed result:"
cat /tmp/seed-output.json | python3 -m json.tool

echo ""
echo "=== Test data injected. Now test with: ./test.sh ==="
