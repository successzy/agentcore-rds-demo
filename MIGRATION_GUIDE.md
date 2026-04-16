# Docker Compose → AgentCore Runtime 迁移指南

本文档结合 `agentcore-rds-demo` 项目的实际代码，详细说明将 Docker Compose 容器镜像迁移到 AWS Bedrock AgentCore Runtime 需要修改的每一个部分。

## 迁移总览

| # | 改动项 | 涉及文件 | 难度 |
|---|--------|----------|------|
| 1 | Web 框架 → `BedrockAgentCoreApp` + `@app.entrypoint` | app.py | 中 |
| 2 | 端口改为 8080，架构改为 arm64 | Dockerfile | 低 |
| 3 | 添加 `bedrock-agentcore`，移除旧 Web 框架 | requirements.txt | 低 |
| 4 | 环境变量搬到 CloudFormation | template-agent.yaml | 低 |
| 5 | 容器间依赖改为 AWS 托管服务 + VPC 配置 | template-infra.yaml | 中 |
| 6 | 创建 IAM Role | template-agent.yaml | 低 |
| 7 | 客户端改用 `invoke_agent_runtime` + session 管理 | 调用方 | 中 |
| 8 | 如需流式输出：return → yield | app.py | 低 |

---

## 一、应用代码改造（核心）

这是迁移中最关键的部分。原来基于 Flask/FastAPI/Express 等 Web 框架的应用，需要改为使用 `bedrock-agentcore` SDK。

### 1.1 替换 Web 框架为 AgentCore SDK

```python
# ❌ 原来 (Flask)
from flask import Flask, request, jsonify
app = Flask(__name__)

# ❌ 原来 (FastAPI)
from fastapi import FastAPI
app = FastAPI()

# ✅ 改为 (AgentCore)
from bedrock_agentcore.runtime import BedrockAgentCoreApp
app = BedrockAgentCoreApp()
```

**对应本项目代码** — `agent/app.py` 第 7、14 行：

```python
from bedrock_agentcore.runtime import BedrockAgentCoreApp
app = BedrockAgentCoreApp()
```

### 1.2 路由处理函数改为 `@app.entrypoint`

AgentCore 只有一个入口函数，没有路由（URL path）概念。所有请求都进同一个 handler。

```python
# ❌ 原来 (Flask) — 多个路由
@app.route("/api/query", methods=["POST"])
def handle_query():
    data = request.json
    ...
    return jsonify(result)

@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})

# ✅ 改为 (AgentCore) — 单一入口
@app.entrypoint
def handler(payload):
    prompt = payload.get("prompt", "")
    ...
    return result          # 单次响应
```

**关键区别：**

| 项目 | Docker Compose (Flask/FastAPI) | AgentCore Runtime |
|------|-------------------------------|-------------------|
| 路由 | 多个 `@app.route("/path")` | 单一 `@app.entrypoint` |
| 请求参数 | `request.json` / `Request` 对象 | `payload` (dict，平台已解析 JSON) |
| 响应方式 | `return jsonify(...)` | `return result` 或 `yield dict` |
| 健康检查 | 自定义 `/health` 路由 | 平台内置 `/ping`，无需实现 |

**对应本项目代码** — `agent/app.py` 第 58-59 行：

```python
@app.entrypoint
def handler(payload):
    prompt = payload.get("prompt", "")
    ...
```

如果原来有多个路由，可以在 handler 内部根据 payload 中的字段做分发：

```python
@app.entrypoint
def handler(payload):
    action = payload.get("action", "")
    if action == "query":
        return handle_query(payload)
    elif action == "health":
        return {"status": "ok"}
```

### 1.3 流式输出（可选）

如果需要流式返回（如调用大模型逐 token 输出），将 `return` 改为 `yield`。SDK 自动将 generator 包装为 SSE (`text/event-stream`) 响应。

```python
# ❌ 单次返回
@app.entrypoint
def handler(payload):
    result = call_llm(payload["prompt"])
    return {"answer": result}

# ✅ 流式返回 — yield dict，SDK 自动转为 SSE
@app.entrypoint
def handler(payload):
    yield {"type": "status", "message": "querying..."}
    for chunk in call_llm_stream(payload["prompt"]):
        yield {"type": "chunk", "text": chunk}
    yield {"type": "done"}
```

**对应本项目代码** — `agent/app.py` 第 121、136、138、140 行：

```python
yield {"type": "db_result", "data": db_data}             # 先返回 DB 结果
...
yield {"type": "llm_chunk", "text": delta["text"]}       # 逐 chunk 返回 LLM 文本
yield {"type": "llm_done", "stopReason": ...}             # 完成标志
```

**注意：** yield 的值必须是 dict（或可 JSON 序列化的对象）。SDK 内部调用 `json.dumps()` 后包装为 SSE 格式 `data: {...}\n\n`。如果 dict 中含有 `Decimal`、`datetime` 等不可序列化类型，需要先转换：

```python
rows_safe = json.loads(json.dumps(rows, default=str))
```

### 1.4 获取 Session 上下文（可选）

如果需要访问 session ID 等平台上下文，handler 签名加第二个参数 `context`：

```python
@app.entrypoint
def handler(payload, context):
    session_id = context.session_id
    ...
```

### 1.5 启动方式

```python
# ❌ 原来
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)

# ✅ 改为 — SDK 固定监听 0.0.0.0:8080（在 Docker 环境中自动检测）
if __name__ == "__main__":
    app.run()
```

**对应本项目代码** — `agent/app.py` 第 144-145 行。

---

## 二、Dockerfile 改造

**对应本项目代码** — `agent/Dockerfile`：

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
EXPOSE 8080
CMD ["python", "app.py"]
```

### 改动要点

| 项目 | Docker Compose 时 | AgentCore Runtime |
|------|-------------------|-------------------|
| 端口 | 任意（如 5000、3000） | **必须 8080** |
| 架构 | amd64 或 arm64 均可 | 推荐 **arm64**（平台 microVM 是 arm64） |
| 镜像体积 | 不敏感 | **尽量小**（影响冷启动时间，约占 5 秒冷启动中的大部分） |
| 多容器 | docker-compose 可定义多个 service | **只支持一个容器**，不支持 sidecar |
| 构建命令 | `docker build .` | `docker buildx build --platform linux/arm64 ...` |

### 典型修改

```dockerfile
# ❌ 原来
EXPOSE 5000
CMD ["gunicorn", "-b", "0.0.0.0:5000", "app:app"]

# ✅ 改为
EXPOSE 8080
CMD ["python", "app.py"]
```

### 减小镜像体积的建议

- 使用 `slim` 或 `alpine` 基础镜像
- `pip install --no-cache-dir`
- 多阶段构建分离编译依赖
- 避免安装不必要的系统包

---

## 三、依赖管理

**对应本项目代码** — `agent/requirements.txt`：

```
bedrock-agentcore
pymysql
boto3
```

### 改动要点

| 操作 | 说明 |
|------|------|
| **添加** `bedrock-agentcore` | 核心 SDK，提供 `BedrockAgentCoreApp`，内置 uvicorn |
| **移除** 旧 Web 框架 | flask、fastapi、gunicorn、uvicorn 等（SDK 自带 uvicorn） |
| **添加** `boto3` | 如果需要调用 Bedrock LLM 或其他 AWS 服务 |
| **保留** 业务依赖 | pymysql、requests 等业务相关库照常保留 |

---

## 四、环境变量传递

**原来**（docker-compose.yml）：

```yaml
services:
  app:
    environment:
      - DB_HOST=mysql
      - DB_PORT=3306
      - DB_PASSWORD=xxx
    env_file:
      - .env
```

**改为**（CloudFormation template-agent.yaml）：

```yaml
AgentCoreRuntime:
  Type: AWS::BedrockAgentCore::Runtime
  Properties:
    EnvironmentVariables:
      DB_HOST: !ImportValue agentcore-rds-RDSEndpoint
      DB_PORT: "3306"
      DB_USER: admin
      DB_PASSWORD: !Ref DBPassword
      DB_NAME: demodb
```

**对应本项目代码** — `template-agent.yaml` 第 60-65 行。

应用代码中读取环境变量的方式完全不变：

```python
host = os.environ["DB_HOST"]
```

**注意：** 敏感信息（如密码）建议使用 AWS Secrets Manager，通过 IAM 权限在运行时读取，而不是写在 CloudFormation 模板中。

---

## 五、网络与服务发现

这是迁移中变化最大的部分之一。Docker Compose 的容器间网络需要全部替换为 AWS 托管服务。

### 5.1 服务替换对照

| Docker Compose 中的服务 | AgentCore 中的替代 |
|--------------------------|---------------------|
| `mysql` / `postgres` 容器 | **RDS** 实例（私有子网） |
| `redis` 容器 | **ElastiCache** |
| `elasticsearch` 容器 | **OpenSearch Service** |
| `nginx` 反向代理 | 不需要（平台自带 endpoint） |
| 容器间 `localhost` / service name 通信 | **不支持**，必须用 AWS 托管服务的 endpoint |

### 5.2 VPC 网络配置

AgentCore 的 microVM 需要放入 VPC 才能访问私有子网中的 RDS 等资源。

**对应本项目代码** — `template-agent.yaml` 第 53-59 行：

```yaml
NetworkConfiguration:
  NetworkMode: VPC
  NetworkModeConfig:
    Subnets:
      - !ImportValue agentcore-rds-PrivateSubnetAId
      - !ImportValue agentcore-rds-PrivateSubnetBId
    SecurityGroups:
      - !ImportValue agentcore-rds-AgentCoreSGId
```

### 5.3 网络拓扑要求

```
┌─────────────────────────────────────────────────┐
│ VPC                                              │
│  ┌────────────────────┐  ┌────────────────────┐ │
│  │ Public Subnet       │  │ Private Subnet      │ │
│  │  ┌──────────────┐  │  │  ┌──────────────┐  │ │
│  │  │ NAT Gateway  │  │  │  │ AgentCore    │  │ │
│  │  └──────────────┘  │  │  │ microVM      │  │ │
│  │                     │  │  └──────┬───────┘  │ │
│  │                     │  │         │          │ │
│  │                     │  │  ┌──────▼───────┐  │ │
│  │                     │  │  │ RDS MySQL    │  │ │
│  │                     │  │  └──────────────┘  │ │
│  └────────────────────┘  └────────────────────┘ │
└─────────────────────────────────────────────────┘
```

- **NAT Gateway**：microVM 访问外部 API（如 Bedrock LLM endpoint）需要走 NAT
- **Security Group**：需要允许 microVM → RDS 的 3306 端口
- 如果不需要访问 VPC 内资源，可以省略 NetworkConfiguration（使用默认公网模式）

---

## 六、IAM 权限

Docker Compose 没有 IAM 概念。AgentCore Runtime 需要一个 IAM Role，用于：
1. 平台拉取 ECR 镜像
2. 容器内调用 AWS 服务（Bedrock、S3、DynamoDB 等）

**对应本项目代码** — `template-agent.yaml` 第 16-39 行：

```yaml
AgentCoreRole:
  Type: AWS::IAM::Role
  Properties:
    AssumeRolePolicyDocument:
      Version: "2012-10-17"
      Statement:
        - Effect: Allow
          Principal:
            Service: bedrock-agentcore.amazonaws.com   # 信任 AgentCore 服务
          Action: sts:AssumeRole
    ManagedPolicyArns:
      - arn:aws:iam::aws:policy/AmazonBedrockFullAccess  # 调用 LLM 需要
    Policies:
      - PolicyName: ECRPull                               # 拉取镜像需要
        PolicyDocument:
          Statement:
            - Effect: Allow
              Action:
                - ecr:GetDownloadUrlForLayer
                - ecr:BatchGetImage
                - ecr:GetAuthorizationToken
              Resource: "*"
```

### 按需添加权限

| 业务需求 | 需要的权限 |
|----------|-----------|
| 调用 Bedrock LLM | `AmazonBedrockFullAccess` |
| 读写 S3 | `s3:GetObject`, `s3:PutObject` |
| 读写 DynamoDB | `dynamodb:GetItem`, `dynamodb:PutItem` |
| 读取 Secrets Manager | `secretsmanager:GetSecretValue` |
| 调用其他 Lambda/API | 对应的 Invoke 权限 |

---

## 七、客户端调用方式

### 7.1 调用方式变化

**原来**（直接 HTTP）：

```bash
curl -X POST http://localhost:5000/api/query \
  -H "Content-Type: application/json" \
  -d '{"prompt": "list all employees"}'
```

**改为**（通过 AWS API，需要 IAM 认证）：

```python
import boto3, json

client = boto3.client("bedrock-agentcore", region_name="us-east-1")
resp = client.invoke_agent_runtime(
    agentRuntimeArn="arn:aws:bedrock-agentcore:us-east-1:123456:runtime/xxx",
    runtimeSessionId="user-session-001",
    payload=json.dumps({"prompt": "list all employees"}).encode(),
    contentType="application/json",
    accept="text/event-stream",          # 流式响应需要
)
```

或使用 AWS CLI：

```bash
aws bedrock-agentcore invoke-agent-runtime \
  --agent-runtime-arn "arn:aws:..." \
  --runtime-session-id "test-001" \
  --payload "$(echo -n '{"prompt":"list"}' | base64)" \
  --region us-east-1 \
  /tmp/output.json
```

### 7.2 Session 管理（新概念）

这是 AgentCore 与普通 HTTP 服务最大的区别之一：

- 每个唯一的 `runtimeSessionId` 分配一个独立的 microVM 容器
- **同一 session 内**的多次调用复用同一个 microVM（延迟从 ~5s 降到 ~0.3s）
- Session 空闲超时默认 15 分钟，最大生命周期 8 小时

**最佳实践：**
- 同一用户的多轮对话使用同一个 session ID
- 不同用户使用不同 session ID（天然隔离）
- 控制首次并发不超过预热池大小（约 10 个），避免冷启动

### 7.3 流式响应解析

对于流式响应，返回体是 SSE 格式：

```
data: {"type": "db_result", "data": {"sql": "...", "data": [...]}}

data: {"type": "llm_chunk", "text": "根据查询结果，"}

data: {"type": "llm_chunk", "text": "共有5名员工..."}

data: {"type": "llm_done", "stopReason": "end_turn"}
```

客户端需要逐行解析。参考本项目的 `test_stream.py` 实现。

---

## 八、部署流程

**原来**（Docker Compose）：

```bash
docker-compose up -d
```

**改为**（参考本项目 `deploy.sh`）：

```bash
# Step 1: 创建 ECR 仓库
aws ecr create-repository --repository-name my-agent

# Step 2: 构建 arm64 镜像并推送到 ECR
docker buildx build --platform linux/arm64 -t $ECR_URI --push ./agent/

# Step 3: 部署基础设施（VPC + RDS 等）
aws cloudformation deploy --template-file template-infra.yaml ...

# Step 4: 部署 AgentCore Runtime
aws cloudformation deploy --template-file template-agent.yaml ...

# Step 5: 等待 Runtime 和 Endpoint 就绪
aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id $ID
```

### 更新镜像

推送新镜像后，CloudFormation 不会检测到 `:latest` tag 的内容变化。需要通过 API 强制刷新：

```bash
aws bedrock-agentcore-control update-agent-runtime \
  --agent-runtime-id $RUNTIME_ID \
  --agent-runtime-artifact '{"containerConfiguration":{"containerUri":"'$ECR_URI'"}}' \
  --role-arn $ROLE_ARN \
  --network-configuration '...'
```

---

## 九、不支持的功能

以下 Docker Compose 功能在 AgentCore Runtime 中不可用：

| 功能 | 说明 |
|------|------|
| 多容器编排 | 不支持 sidecar，只能单容器 |
| Volume 挂载 | 无持久化文件系统（Preview 中支持 session 级别文件保留） |
| 端口映射 | 固定 8080，不可更改 |
| 自定义网络 | 只能用 VPC 模式或默认公网模式 |
| docker-compose scale | 平台自动管理扩缩容，不可手动控制 |
| 容器间链接 | 不支持，改用 AWS 托管服务 |
| 健康检查自定义 | 平台内置 `/ping`，可通过 `@app.ping` 自定义返回值 |
| SnapStart / Provisioned Concurrency | 不支持，只有平台管理的预热池（约 10 个） |

---

## 十、性能特征参考

基于本项目压测数据（详见 `LOAD_TEST_REPORT.md`）：

| 指标 | 数值 |
|------|------|
| 冷启动（首次请求） | ~5,600ms（平台侧开销，用户不可控） |
| 预热容器（Standby Pool） | ~590ms |
| Session 复用（Warm） | ~370ms |
| 容器内处理时间 | ~10-15ms |
| 预热池大小 | ~10 个（平台管理，不可配置） |
| Session 空闲超时 | 15 分钟（可配置） |
| microVM 最大生命周期 | 8 小时（可配置） |
| 限流 | 25 req/s（每 agent 每账户） |
| Session 保活成本 | ~$0.87/session/月（128MB 最低） |
