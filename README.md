# AgentCore RDS Streaming Demo

在 AWS Bedrock AgentCore Runtime 上运行的 Agent，演示：
- Agent 查询 RDS MySQL 数据库
- 调用 Bedrock LLM (Amazon Nova Lite) 流式总结查询结果
- 通过 SSE (Server-Sent Events) 流式输出
- Cognito JWT 认证，浏览器可直接访问

## 快速开始

### 前置条件

- AWS CLI v2（已配置 credentials）
- Docker（支持 buildx，用于构建 arm64 镜像）
- Python 3.10+
- 区域：us-east-1

### 1. 一键部署

```bash
./deploy.sh <DB_PASSWORD>
```

该脚本自动完成以下步骤：
1. 创建 ECR 仓库，构建 arm64 镜像并推送
2. 部署基础设施 — VPC、RDS MySQL、Cognito User Pool
3. 部署 AgentCore Runtime — IAM Role、容器配置、JWT Authorizer
4. 等待 Runtime 和 Endpoint 就绪
5. 创建测试用户 `testuser@example.com` / `<TEST_PASSWORD>`

部署完成后会输出所有关键信息：
```
Runtime ARN:    arn:aws:bedrock-agentcore:us-east-1:xxxx:runtime/xxx
Cognito Pool:   us-east-1_xxxxxxx
Cognito Client: xxxxxxxxxxxxxxxxx
Test user:      testuser@example.com / <TEST_PASSWORD>
```

### 2. 初始化测试数据

```bash
./seed-db.sh <DB_PASSWORD>
```

通过临时 Lambda 函数向 RDS 注入 5 条员工测试数据（Lambda 可访问私有子网中的 RDS）。

### 3. 测试

#### 方式 A：命令行流式测试（boto3 SDK 调用）

```bash
python3 test_stream.py --prompt "list all employees"
```

输出示例：
```
[DB Result] SQL: SELECT * FROM employees
  Rows: 5
    {'id': 1, 'name': 'Alice', 'department': 'Engineering', ...}
    ...
根据查询结果，所有员工的信息如下：
1. Alice - Engineering - 120000.00 ...
...
[LLM Done] stopReason=end_turn
Total: 6692ms  LLM output: 385 chars
```

Session 复用（跳过冷启动）：
```bash
# 第一次（~5s 冷启动）
python3 test_stream.py --prompt "list all employees" --session my-session

# 第二次（~0.5s）
python3 test_stream.py --prompt "count employees" --session my-session
```

#### 方式 B：浏览器访问（Bearer Token + SSE）

```bash
# 启动前端
cd frontend && python3 -m http.server 8080
```

打开 `http://localhost:8080`（VS Code Remote SSH 用户请先做端口转发），填入配置：

| 字段 | 值 |
|------|-----|
| Endpoint | `https://bedrock-agentcore.us-east-1.amazonaws.com` |
| Runtime ARN | deploy.sh 输出的 ARN |
| User Pool ID | deploy.sh 输出的 Cognito Pool ID |
| Client ID | deploy.sh 输出的 Cognito Client ID |
| Email / Password | `testuser@example.com` / deploy.sh 输出的密码 |

操作步骤：Login → 输入问题 → 发送 → 查看流式输出。

#### 方式 C：并发压测（Bearer Token）

```bash
# 5 并发 2 轮
python3 loadtest_bearer.py 5 2

# 20 并发 3 轮
python3 loadtest_bearer.py 20 3
```

输出示例：
```
=== Round 1 ===
  user= 0  first_byte=    701ms  total=   1682ms  llm=218chars  OK
  user= 1  first_byte=    827ms  total=   1779ms  llm=213chars  OK
  ...
  first_byte_ms: Min=682  Avg=796  P50=701  P90=1085  Max=1085
  total_ms:      Min=1682 Avg=1884 P50=1779 P90=2180  Max=2180

=== Round 2 (Session 复用) ===
  user= 0  first_byte=    337ms  total=   1331ms  llm=238chars  OK
  ...
  first_byte_ms: Min=280  Avg=319  P50=328  P90=340  Max=340
```

#### 方式 D：并发压测（boto3 SDK 调用，无认证）

```bash
# 20 并发，2 轮 session 复用测试
python3 loadtest2.py 20
```

### 可用的 Prompt

| Prompt | 触发的 SQL |
|--------|-----------|
| `list all employees` | `SELECT * FROM employees` |
| `show me the data` | `SELECT * FROM employees` |
| `查一下所有员工` | `SELECT * FROM employees` |
| `count` | `SELECT COUNT(*) as total FROM employees` |
| `员工数量` | `SELECT COUNT(*) as total FROM employees` |
| `test connection` | `SELECT 1 as connected, NOW() as server_time` |
| 其他任意文字 | `SELECT * FROM employees LIMIT 5` |

LLM 会根据 SQL 查询结果和你的问题生成自然语言回答。

### 4. 更新 Agent 代码

修改 `agent/app.py` 后，重新构建镜像并更新 Runtime：

```bash
# 构建并推送镜像
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
ECR_URI="${ACCOUNT_ID}.dkr.ecr.us-east-1.amazonaws.com/agentcore-rds-demo:latest"
aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin ${ACCOUNT_ID}.dkr.ecr.us-east-1.amazonaws.com
docker buildx build --platform linux/arm64 -t ${ECR_URI} --push ./agent/

# 触发 Runtime 更新（CloudFormation 不会检测 :latest 内容变化）
RUNTIME_ID="<your-runtime-id>"
aws bedrock-agentcore-control update-agent-runtime \
  --agent-runtime-id "${RUNTIME_ID}" \
  --agent-runtime-artifact '{"containerConfiguration":{"containerUri":"'${ECR_URI}'"}}' \
  --role-arn "arn:aws:iam::${ACCOUNT_ID}:role/agentcore-rds-demo-role" \
  --network-configuration '{"networkMode":"VPC","networkModeConfig":{"subnets":["<subnet-a>","<subnet-b>"],"securityGroups":["<sg-id>"]}}' \
  --region us-east-1
```

### 5. 清理资源

```bash
./cleanup.sh
```

删除顺序：Lambda seed 函数 → AgentCore Runtime & Endpoint → Agent CFN stack → Infra CFN stack → ECR 镜像。

## 项目结构

```
agentcore-rds-demo/
│
├── agent/                          # Agent 容器（部署到 AgentCore Runtime）
│   ├── app.py                      # 业务逻辑：DB 查询 + LLM 流式输出
│   ├── requirements.txt            # bedrock-agentcore, pymysql, boto3
│   └── Dockerfile                  # arm64, Python 3.12, 端口 8080
│
├── frontend/                       # 浏览器测试页
│   └── index.html                  # Cognito 登录 + SSE 流式渲染
│
├── template-infra.yaml             # CloudFormation：VPC + RDS + Cognito
├── template-agent.yaml             # CloudFormation：IAM + AgentCore Runtime + JWT Authorizer
├── deploy.sh                       # 一键部署
├── seed-db.sh                      # 初始化测试数据（通过临时 Lambda）
├── cleanup.sh                      # 资源清理
│
├── test.sh                         # 基本测试（非流式，aws cli）
├── test_stream.py                  # 单次流式测试（boto3 SDK）
├── loadtest_bearer.py              # 并发压测（HTTPS + Bearer Token）
├── loadtest.py                     # 并发压测（boto3 SDK）
├── loadtest2.py                    # Session 复用压测
│
├── README.md                       # 本文档
├── ARCHITECTURE.md                 # 架构与实现逻辑
├── MIGRATION_GUIDE.md              # Docker Compose → AgentCore 迁移指南
└── LOAD_TEST_REPORT.md             # 压测报告
```

## 技术栈

| 组件 | 技术 |
|------|------|
| Agent 框架 | bedrock-agentcore SDK (Python) |
| LLM | Amazon Nova Lite (`us.amazon.nova-lite-v1:0`) via `converse_stream` |
| 数据库 | RDS MySQL 8.0 (db.t3.micro, 私有子网) |
| 认证 | Cognito User Pool + AgentCore CustomJWTAuthorizer |
| 流式输出 | SSE (text/event-stream), handler yield dict |
| 基础设施 | CloudFormation (VPC, RDS, Cognito, IAM, AgentCore Runtime) |
| 容器 | arm64 Python 3.12-slim, 端口 8080 |

## 性能参考

| 场景 | First Byte | 端到端（含 LLM） |
|------|-----------|-----------------|
| 冷启动 | ~5,600ms | ~6,700ms |
| 预热容器 | ~590ms | ~1,700ms |
| Session 复用 | ~320ms | ~1,400ms |

- 预热池约 10 个容器（平台管理，不可配置）
- Session 空闲超时 15 分钟，最大生命周期 8 小时
- 限流 25 req/s（每 agent 每账户）

## 相关文档

- [ARCHITECTURE.md](ARCHITECTURE.md) — 系统架构、各层实现逻辑、SSE 协议、网络拓扑
- [MIGRATION_GUIDE.md](MIGRATION_GUIDE.md) — 从 Docker Compose 迁移到 AgentCore Runtime 的完整指南
- [LOAD_TEST_REPORT.md](LOAD_TEST_REPORT.md) — 详细压测报告（冷启动、预热池、Session 复用、计费模型）
