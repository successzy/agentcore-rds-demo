# AgentCore Runtime Streaming Demo — 架构与实现逻辑

## 1. 系统总览

本项目演示如何在 AWS Bedrock AgentCore Runtime 上运行一个 Agent 容器，实现：
- 浏览器通过 Cognito JWT 认证直接访问
- Agent 查询 RDS MySQL 数据库
- 调用 Bedrock LLM (Amazon Nova Lite) 对查询结果进行总结
- 通过 SSE (Server-Sent Events) 流式输出到浏览器

### 端到端请求流程

```
浏览器                    Cognito                AgentCore 平台            microVM 容器              RDS / Bedrock
  │                         │                       │                        │                         │
  │  ① InitiateAuth        │                       │                        │                         │
  │  (email + password) ──→│                       │                        │                         │
  │                         │                       │                        │                         │
  │  ② IdToken (JWT)  ←────│                       │                        │                         │
  │                         │                       │                        │                         │
  │  ③ POST /invocations   │                       │                        │                         │
  │  Authorization: Bearer JWT ──────────────────→│                        │                         │
  │  Accept: text/event-stream                      │                        │                         │
  │                         │                       │                        │                         │
  │                         │  ④ 验证 JWT           │                        │                         │
  │                         │  (OIDC公钥本地校验) ←→│                        │                         │
  │                         │                       │                        │                         │
  │                         │                       │  ⑤ 路由到 microVM      │                         │
  │                         │                       │  (按 sessionId) ──────→│                        │
  │                         │                       │                        │                         │
  │                         │                       │                        │  ⑥ pymysql 查询        │
  │                         │                       │                        │────────────────────────→│
  │                         │                       │                        │  ← rows                 │
  │                         │                       │                        │                         │
  │  ⑦ SSE: db_result ←──────────────────────────────────────────────────────│                        │
  │                         │                       │                        │                         │
  │                         │                       │                        │  ⑧ converse_stream     │
  │                         │                       │                        │────────────────────────→│
  │                         │                       │                        │  ← token stream         │
  │                         │                       │                        │                         │
  │  ⑨ SSE: llm_chunk ←─────────────────────────────────────────────────────│  (逐 token)            │
  │  ⑨ SSE: llm_chunk ←─────────────────────────────────────────────────────│                        │
  │  ...                    │                       │                        │                         │
  │  ⑩ SSE: llm_done ←──────────────────────────────────────────────────────│                        │
  │                         │                       │                        │                         │
```

## 2. 项目文件结构

```
agentcore-rds-demo/
│
├── agent/                          # Agent 容器（部署到 AgentCore Runtime）
│   ├── app.py                      # 核心业务逻辑：DB查询 + LLM流式输出
│   ├── requirements.txt            # 依赖：bedrock-agentcore, pymysql, boto3
│   └── Dockerfile                  # arm64 镜像，端口 8080
│
├── frontend/                       # 浏览器测试页
│   └── index.html                  # Cognito 登录 + SSE 流式渲染
│
├── template-infra.yaml             # CloudFormation：VPC + RDS + Cognito
├── template-agent.yaml             # CloudFormation：IAM + AgentCore Runtime + JWT Authorizer
├── deploy.sh                       # 一键部署脚本
│
├── test_stream.py                  # 单次流式测试（boto3 SDK 调用）
├── loadtest_bearer.py              # 并发压测（HTTPS + Bearer Token）
├── loadtest.py                     # 并发压测（boto3 SDK 调用，无认证）
├── loadtest2.py                    # Session 复用压测
│
├── seed-db.sh                      # 初始化测试数据
├── cleanup.sh                      # 资源清理
├── ARCHITECTURE.md                 # 本文档
├── MIGRATION_GUIDE.md              # Docker Compose → AgentCore 迁移指南
└── LOAD_TEST_REPORT.md             # 压测报告
```

## 3. 各层实现详解

### 3.1 认证层 — Cognito + JWT Authorizer

#### 基础设施配置

Cognito 资源定义在 `template-infra.yaml`：

| 资源 | 类型 | 作用 |
|------|------|------|
| CognitoUserPool | `AWS::Cognito::UserPool` | 用户池，email 登录，密码策略宽松（测试用） |
| CognitoUserPoolDomain | `AWS::Cognito::UserPoolDomain` | Hosted UI 域名 |
| CognitoAppClient | `AWS::Cognito::UserPoolClient` | 前端 App Client，无 secret，支持 USER_PASSWORD_AUTH |

AgentCore Authorizer 配置在 `template-agent.yaml`：

```yaml
AuthorizerConfiguration:
  CustomJWTAuthorizer:
    DiscoveryUrl: https://cognito-idp.{region}.amazonaws.com/{poolId}/.well-known/openid-configuration
    AllowedAudience:
      - {cognitoAppClientId}
```

#### 认证流程

```
客户端                              Cognito                         AgentCore
  │                                   │                               │
  │  POST InitiateAuth               │                               │
  │  AuthFlow: USER_PASSWORD_AUTH    │                               │
  │  {email, password}  ────────────→│                               │
  │                                   │                               │
  │  ← {IdToken, AccessToken, ...}   │                               │
  │                                   │                               │
  │  POST /invocations                │                               │
  │  Authorization: Bearer <IdToken> ──────────────────────────────→│
  │                                   │                               │
  │                                   │  ← GET /.well-known/         │
  │                                   │     openid-configuration     │
  │                                   │  → JWKS 公钥                 │
  │                                   │                               │
  │                                   │     AgentCore 本地验证：       │
  │                                   │     1. JWT 签名（用 JWKS 公钥）│
  │                                   │     2. aud == AppClientId     │
  │                                   │     3. exp 未过期             │
  │                                   │     → 通过 → 转发到 microVM   │
```

关键点：AgentCore **本地验证** JWT，不回调任何外部服务。JWKS 公钥会被缓存。

### 3.2 平台层 — AgentCore Runtime

#### 资源配置

定义在 `template-agent.yaml`：

```yaml
AWS::BedrockAgentCore::Runtime
  ├── ContainerUri:  ECR 镜像地址（arm64）
  ├── ProtocolConfiguration: HTTP
  ├── AuthorizerConfiguration: CustomJWTAuthorizer → Cognito
  ├── NetworkConfiguration: VPC 模式（私有子网，可访问 RDS）
  └── EnvironmentVariables: DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME
```

#### 平台行为（用户不可控）

| 行为 | 说明 |
|------|------|
| Session 隔离 | 每个 `runtimeSessionId` 分配独立 microVM |
| 预热池 | 维护 ~10 个 standby 容器，首次请求 ~590ms |
| 冷启动 | 超出预热池的请求需要 ~5,600ms（镜像拉取+调度） |
| Session 复用 | 同 sessionId 后续请求命中已有 microVM，~370ms |
| 空闲超时 | 15 分钟无请求则释放 microVM |
| 最大生命周期 | 8 小时后强制释放 |
| 限流 | 25 req/s（每 agent 每账户） |

#### 请求路由

```
请求到达 AgentCore
  │
  ├─ sessionId 对应的 microVM 存在且空闲？
  │   └─ 是 → 直接转发（~370ms）
  │
  ├─ 预热池有可用容器？
  │   └─ 是 → 分配一个预热容器给该 sessionId（~590ms）
  │
  └─ 都没有
      └─ 冷启动新 microVM（~5,600ms）
```

### 3.3 Agent 容器 — app.py

这是唯一需要编写的业务代码。

#### 框架入口

```python
from bedrock_agentcore.runtime import BedrockAgentCoreApp

app = BedrockAgentCoreApp()          # 基于 Starlette，内置 uvicorn
bedrock = boto3.client("bedrock-runtime")  # 用于调用 LLM

@app.entrypoint                      # 注册为唯一请求处理入口
def handler(payload):                # payload 是平台解析好的 dict
    ...
    yield {...}                      # yield dict → SDK 自动转为 SSE

if __name__ == "__main__":
    app.run()                        # 监听 0.0.0.0:8080
```

#### SDK 内部处理流程

```
POST /invocations 到达容器 8080 端口
  │
  ▼
BedrockAgentCoreApp._handle_invocation()
  │  解析 JSON payload
  │  构建 RequestContext（session_id, request_id, headers）
  │  调用 handler(payload)
  │
  ├─ handler 返回普通值？ → Response(json.dumps(result))
  │
  └─ handler 是 generator（有 yield）？
     → StreamingResponse(media_type="text/event-stream")
        每次 yield 的 dict → json.dumps → "data: {...}\n\n"
```

#### handler 内部逻辑

```
handler(payload) 被调用
  │
  │  从 payload 提取 prompt
  │
  ├── Phase 0: DB 查询 ──────────────────────────────────────┐
  │   pymysql.connect(DB_HOST, DB_PORT, ...)                 │
  │   根据 prompt 关键词选择 SQL：                             │
  │     "list"/"show"/"查" → SELECT * FROM employees          │
  │     "count"/"数量"     → SELECT COUNT(*)                   │
  │     "test"/"ping"      → SELECT 1                          │
  │     其他               → SELECT * FROM employees LIMIT 5   │
  │   执行 SQL，拿到 rows                                      │
  │   写入 request_log 表（计时数据，用于性能分析）              │
  │   关闭 DB 连接                                             │
  │                                                            │
  ├── Phase 1: 返回 DB 结果 ──────────────────────────────────┤
  │   rows 转为 JSON 安全类型（Decimal→str, date→str）         │
  │   yield {"type": "db_result", "data": {...}}              │
  │         → 客户端收到第一个 SSE 事件                        │
  │                                                            │
  ├── Phase 2: LLM 流式生成 ──────────────────────────────────┤
  │   构造 prompt：                                            │
  │     system: "你是一个数据库助手..."                         │
  │     user: "查询结果：{rows}\n\n用户问题：{prompt}"          │
  │                                                            │
  │   bedrock.converse_stream(                                 │
  │     modelId="us.amazon.nova-lite-v1:0",                   │
  │     messages=[{role: "user", content: [{text: ...}]}],    │
  │     system=[{text: system_prompt}]                        │
  │   )                                                        │
  │                                                            │
  │   遍历 response["stream"]：                                │
  │     contentBlockDelta → yield {"type":"llm_chunk","text":} │
  │     messageStop       → yield {"type":"llm_done",...}      │
  └────────────────────────────────────────────────────────────┘
```

### 3.4 客户端层

#### 浏览器端 (frontend/index.html)

单页面应用，纯 vanilla JS，无框架依赖。

**登录逻辑：**
```
用户输入 email + password
  → fetch("https://cognito-idp.{region}.amazonaws.com/", {
      method: "POST",
      headers: { "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth" },
      body: { AuthFlow: "USER_PASSWORD_AUTH", ClientId, AuthParameters: {USERNAME, PASSWORD} }
    })
  → 保存返回的 IdToken 到内存变量
```

**发送请求 + SSE 解析：**
```
用户输入问题，点击发送
  → fetch(agentcore_url, {
      headers: {
        "Authorization": "Bearer " + idToken,
        "Accept": "text/event-stream",
        "x-amzn-bedrock-agentcore-runtime-session-id": sessionId
      },
      body: { "prompt": question }
    })
  → resp.body.getReader()
  → 循环 reader.read()：
      收到 bytes → 解码为文本 → 按 \n 分行
      每行 "data: {...}" → JSON.parse
        type == "db_result"  → 显示查询结果表格
        type == "llm_chunk"  → 追加文字到气泡（实时打字效果）
        type == "llm_done"   → 显示耗时统计
        type == "error"      → 显示红色错误提示
```

#### 并发测试脚本 (loadtest_bearer.py)

```
1. Cognito 登录，拿到 JWT（所有并发线程共享同一个 token）
2. 为每个模拟用户分配固定 session ID
3. ThreadPoolExecutor(max_workers=N) 并发发送请求：
   - urllib.request.Request + Bearer token
   - 记录 first_byte 时间（urlopen 返回的时刻）
   - 读取完整 SSE body，统计 llm_chars / chunks
   - 记录 total 时间
4. Round 2 复用相同 session ID → 验证 microVM 复用效果
5. 输出统计：Min / Avg / P50 / P90 / Max
```

## 4. SSE 事件协议

Agent 和客户端之间通过以下 SSE 事件类型通信：

| 事件类型 | 方向 | 含义 | 数据结构 |
|----------|------|------|----------|
| `db_result` | Agent → 客户端 | DB 查询完成，返回结果 | `{"type":"db_result","data":{"status":"success","sql":"...","data":[...]}}` |
| `llm_chunk` | Agent → 客户端 | LLM 生成的一个文本片段 | `{"type":"llm_chunk","text":"..."}` |
| `llm_done` | Agent → 客户端 | LLM 生成完成 | `{"type":"llm_done","stopReason":"end_turn"}` |
| `error` | Agent → 客户端 | DB 查询失败 | `{"type":"error","message":"..."}` |
| `llm_error` | Agent → 客户端 | LLM 调用失败 | `{"type":"llm_error","message":"..."}` |

原始 SSE 格式示例：
```
data: {"type":"db_result","data":{"status":"success","sql":"SELECT * FROM employees","data":[{"id":1,"name":"Alice",...}]}}

data: {"type":"llm_chunk","text":"根据"}

data: {"type":"llm_chunk","text":"查询结果，"}

data: {"type":"llm_chunk","text":"共有5名员工。"}

data: {"type":"llm_done","stopReason":"end_turn"}

```

## 5. 部署流程

`deploy.sh` 执行以下步骤：

```
Step 1: 创建 ECR 仓库（如不存在）
         │
Step 2: docker buildx build --platform linux/arm64 → push 到 ECR
         │
Step 3: CloudFormation 部署 infra stack
         ├── VPC (10.0.0.0/16)
         ├── Public Subnet + NAT Gateway（microVM 出网用）
         ├── Private Subnet x2（RDS + microVM）
         ├── Security Groups
         ├── RDS MySQL 8.0 (db.t3.micro)
         ├── Cognito User Pool + App Client + Domain
         │
Step 4: CloudFormation 部署 agent stack
         ├── IAM Role（信任 bedrock-agentcore.amazonaws.com）
         │   ├── AmazonBedrockFullAccess（调 LLM）
         │   └── ECR Pull（拉镜像）
         ├── AgentCore Runtime
         │   ├── 容器镜像：ECR URI
         │   ├── 网络：VPC 模式（私有子网）
         │   ├── 认证：CustomJWTAuthorizer → Cognito OIDC
         │   └── 环境变量：DB 连接信息
         │
Step 5: 等待 Runtime + Endpoint 状态变为 READY
         │
Step 6: 输出 Cognito 配置信息
         │
Step 7: 创建测试用户 testuser@example.com / <TEST_PASSWORD>
```

更新镜像时，CloudFormation 不会检测 `:latest` tag 的内容变化，需要额外调用：
```bash
aws bedrock-agentcore-control update-agent-runtime \
  --agent-runtime-id $ID \
  --agent-runtime-artifact '{"containerConfiguration":{"containerUri":"'$ECR_URI'"}}'
```

## 6. 网络拓扑

```
┌─────────────────────────────────────────────────────────────┐
│ VPC 10.0.0.0/16                                             │
│                                                              │
│  ┌─────────────────────────┐                                │
│  │ Public Subnet 10.0.0.0/24│                               │
│  │  ┌───────────────────┐  │                                │
│  │  │ NAT Gateway       │  │   ← microVM 出网（调 Bedrock API）│
│  │  │ + Elastic IP      │  │                                │
│  │  └───────────────────┘  │                                │
│  │  Internet Gateway ──→ 公网│                               │
│  └─────────────────────────┘                                │
│                                                              │
│  ┌─────────────────────────┐  ┌─────────────────────────┐  │
│  │ Private Subnet A         │  │ Private Subnet B         │  │
│  │ 10.0.1.0/24 (us-east-1a)│  │ 10.0.2.0/24 (us-east-1b)│  │
│  │                          │  │                          │  │
│  │  ┌──────────────────┐   │  │                          │  │
│  │  │ AgentCore microVM│   │  │                          │  │
│  │  │ (SG: AgentCoreSG)│   │  │                          │  │
│  │  └────────┬─────────┘   │  │                          │  │
│  │           │ :3306       │  │                          │  │
│  │  ┌────────▼─────────┐   │  │  ┌──────────────────┐   │  │
│  │  │ RDS MySQL 8.0    │   │  │  │ RDS (standby AZ) │   │  │
│  │  │ (SG: RDSSG)      │   │  │  │                  │   │  │
│  │  └──────────────────┘   │  │  └──────────────────┘   │  │
│  └─────────────────────────┘  └─────────────────────────┘  │
└─────────────────────────────────────────────────────────────┘
```

Security Group 规则：
- **AgentCoreSG**: 无入站规则（平台管理入站）
- **RDSSG**: 允许 AgentCoreSG → 3306（仅 Agent 容器可访问数据库）

## 7. 性能数据

### 延迟分布（来自压测）

| 场景 | First Byte | 端到端（含 LLM 生成） |
|------|-----------|---------------------|
| 冷启动（超出预热池） | ~5,600ms | ~6,700ms |
| 预热容器（Standby Pool） | ~590ms | ~1,700ms |
| Session 复用（Warm） | ~320ms | ~1,400ms |

### Bearer Token vs boto3 SDK

| 方式 | 认证开销 | 适用场景 |
|------|---------|---------|
| Bearer Token (HTTPS) | ~0ms（JWT 本地验证） | 浏览器、第三方客户端 |
| boto3 SDK (SigV4) | ~10ms（签名计算） | 后端服务、脚本 |

### 计费

| 资源 | 单价 | 说明 |
|------|------|------|
| CPU | $0.0895/vCPU-hour | 空闲时免费 |
| Memory | $0.00945/GB-hour | 按峰值，持续计费 |
| Session 保活（128MB） | ~$0.87/session/月 | 空闲仅收内存费 |
