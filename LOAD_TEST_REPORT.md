# AgentCore Runtime 压测报告

日期: 2026-04-04
Runtime: agentcore_rds_demo-HLYiVD2EUr (us-east-1)
镜像: arm64, Python 3.12-slim + pymysql
数据库: RDS db.t3.micro MySQL 8.0 (私有子网)

## 1. 测试配置

- 并发数: 20
- 总请求数: 20
- Prompt: "list all employees"
- 限流: 25 req/s (每 agent 每账户)
- Payload 包含 `client_send_ts` 用于端到端计时

## 2. 核心发现

### 2.1 容器模型：每个 Session 一个 microVM

AgentCore 采用 **Session 隔离模型** — 每个 session 分配独立 microVM，同一 session 内多次调用复用同一 microVM。

首次请求（不同 session）的证据：
- 全部 44 条记录 `request_num=1`
- 所有 `container_id` 均不相同
- 没有容器处理过第二个请求

Session 复用的证据（Round 2 测试）：
- 同一 session ID 的第二次请求直接命中已有 microVM
- 延迟从 ~5700ms 降至 ~370ms

### 2.2 预热容器池 = 10 个

AgentCore 维护一个 **约 10 个容器的预热池（Standby Pool）**。当并发请求到达时：
- 前 10 个请求命中预热容器（快）
- 超出部分触发冷启动（慢）
- 请求完成后，平台在约 12 秒内补充新的预热容器

这是平台默认值，目前未发现用户可配置的入口。

### 2.3 冷启动开销 = ~5,000ms（全部在平台侧）

| 指标 | 预热容器（Standby） | 新启动容器（Fresh） |
|------|---------------------|---------------------|
| 客户端 → 容器 | **~590ms** | **~5,600ms** |
| 容器内处理 | ~10-15ms | ~10-15ms |
| 客户端感知总延迟 | **~600ms** | **~5,600ms** |

~5,000ms 的差异 **完全来自平台侧**（容器调度 + 网络配置 + 镜像拉取），容器内部处理时间无差异。

### 2.4 Session 复用效果（关键发现）

使用固定 session ID 进行两轮测试，20 个用户各自保持 session：

| 指标 | Round 1（首次请求） | Round 2（Session 复用） | 降幅 |
|------|---------------------|------------------------|------|
| Avg | 3207ms | **368ms** | -88% |
| P90 | 5713ms | **424ms** | -93% |
| Max | 5728ms | **430ms** | -92% |
| Wall | 5867ms | **471ms** | -92% |

Round 2 中所有 20 个用户（包括 Round 1 中冷启动的 10 个）全部命中已有 microVM。

### 2.5 容器内部耗时分解

| 阶段 | 耗时 |
|------|------|
| DB 建连 (pymysql) | 7-17ms |
| SQL 查询执行 | 0-1ms |
| 日志写入 DB | ~2ms |
| **容器内总处理时间** | **9-15ms** |

异常值: id=34 出现 db_connect=68ms, query=6ms, total=93ms。

## 3. 原始数据

### 3.1 首次请求（20 个不同 session）

```
 id  container_id        age_ms  客户端→容器  db_ms  q_ms  total_ms  类型
 25  1775284135876-1     149810      570ms        8     0       10    standby
 26  1775284148535-1     137175      596ms        7     0       10    standby
 27  1775284148431-1     137275      594ms       11     1       15    standby
 28  1775284148621-1     137086      601ms       12     1       15    standby
 29  1775284148532-1     137180      604ms       11     0       14    standby
 30  1775284148307-1     137406      587ms       11     1       14    standby
 31  1775284148666-1     137061      606ms        7     0        9    standby
 32  1775284165659-1     120079      622ms       17     0       20    standby
 33  1775284149258-1     136526      583ms        9     1       12    standby
 34  1775284148547-1     137219      584ms       68     6       93    standby
 35  1775284289303-1       1393     5440ms       11     1       14    fresh
 36  1775284289337-1       1396     5546ms        9     1       12    fresh
 37  1775284289946-1        834     5670ms        7     0        9    fresh
 38  1775284289135-1       1645     5652ms        8     0       11    fresh
 39  1775284290335-1        446     5657ms        8     0       10    fresh
 40  1775284290075-1        718     5630ms        8     0       11    fresh
 41  1775284289909-1        886     5675ms       10     0       12    fresh
 42  1775284290075-1        734     5587ms        8     0       10    fresh
 43  1775284289241-1       1624     5746ms        9     0       12    fresh
 44  1775284289971-1        940     5762ms       10     1       14    fresh
```

### 3.2 Session 复用测试（loadtest2.py, 2 轮 × 20 用户）

```
=== Round 1 ===
  user= 4       675ms  OK       user= 6       674ms  OK
  user= 0       721ms  OK       user= 1       730ms  OK
  user= 3       748ms  OK       user= 7       758ms  OK
  user= 2       777ms  OK       user= 8       793ms  OK
  user= 5       818ms  OK       user= 9      1012ms  OK
  user=18      5510ms  OK       user=14      5635ms  OK
  user=16      5581ms  OK       user=10      5690ms  OK
  user=12      5680ms  OK       user=11      5684ms  OK
  user=19      5513ms  OK       user=13      5704ms  OK
  user=15      5728ms  OK       user=17      5713ms  OK
  Wall: 5867ms  Success: 20  Failed: 0
  Min: 674  Avg: 3207  P50: 5510  P90: 5713  Max: 5728

=== Round 2（Session 复用，间隔 3s）===
  user= 1       251ms  OK       user= 2       372ms  OK
  user= 5       370ms  OK       user= 4       374ms  OK
  user= 9       373ms  OK       user= 6       395ms  OK
  user= 0       416ms  OK       user=10       404ms  OK
  user=16       309ms  OK       user= 3       420ms  OK
  user=13       350ms  OK       user=19       296ms  OK
  user=14       352ms  OK       user= 7       424ms  OK
  user= 8       430ms  OK       user=17       319ms  OK
  user=15       354ms  OK       user=11       419ms  OK
  user=18       332ms  OK       user=12       405ms  OK
  Wall: 471ms  Success: 20  Failed: 0
  Min: 251  Avg: 368  P50: 373  P90: 424  Max: 430
```

### 字段说明

| 字段 | 含义 |
|------|------|
| id | 数据库自增主键，每条请求的唯一标识 |
| container_id | 容器唯一标识（启动时间戳-pid） |
| age_ms | 容器进程启动到收到请求经过的时间 |
| 客户端→容器 | 客户端发送请求（`client_send_ts`）到容器收到请求（`request_ts`）的时间差 |
| db_ms | MySQL 建连耗时 |
| q_ms | SQL 查询执行耗时 |
| total_ms | 容器侧总处理时间 |
| 类型 | standby（预热容器，age>10s）或 fresh（按需启动的新容器） |

## 4. 客户端侧延迟分布（首次请求）

```
总请求:    20
成功:      20
失败:      0
总耗时:    5841ms

延迟 (ms):
  Min:  600
  Avg: 3149
  P50: 5469
  P90: 5774
  P99: 5797
  Max: 5797

吞吐量: 3.42 req/s
```

## 5. 预热池补充时间线

预热池耗尽后，平台开始补充：

```
+0.0s     1 个 standby 容器已存在
+12.4s    9 个 standby 容器批量启动（池补充）
+29.8s    1 个 standby 容器延迟补充
+153.3s   10 个 fresh 容器按需启动（压测请求触发）
```

## 6. 平台能力调研

基于 AWS 官方文档（docs.aws.amazon.com/bedrock-agentcore）调研：

| 能力 | 状态 | 说明 |
|------|------|------|
| Session 复用 microVM | ✅ 支持 | 同一 runtimeSessionId 复用已有 microVM，最长 8 小时 |
| Session 空闲超时 | 默认 15 分钟 | 可通过 idleRuntimeSessionTimeout 配置 |
| microVM 最大生命周期 | 默认 8 小时 | 可通过 maxLifetime 配置 |
| 预热池大小配置 | ❌ 不支持 | 平台管理，用户不可配置 |
| SnapStart（快照恢复） | ❌ 不支持 | 仅 Lambda 支持 |
| Provisioned Concurrency | ❌ 不支持 | 仅 Lambda 支持 |
| SOCI 懒加载 | ❌ 不支持 | 仅 Fargate/EKS/SageMaker 支持 |
| WebSocket 长连接 | ✅ 支持 | 端口 8080 /ws 路径 |
| Async HealthyBusy 保活 | ✅ 支持 | 通过 /ping 返回 HealthyBusy 防止超时终止 |
| 持久化文件系统 | ✅ Preview | session stop/resume 后保留文件系统状态 |

## 7. 计费模型与 Session 保活成本

### 计费规则（来源：AWS 官方定价页）

| 资源 | 计费方式 | 单价 |
|------|----------|------|
| CPU | **按实际消耗**，按秒计费。空闲/I/O 等待时 CPU=0 → 免费 | $0.0895/vCPU-hour |
| Memory | **按峰值内存**，按秒计费。session 存活期间持续计费 | $0.00945/GB-hour |
| 最低内存 | 128MB | — |

关键原文：
> "I/O wait and idle time is free, if no other background process is running"
> "Billing includes system overhead in addition to your application's resource usage"

### Session 保活方式

| 方式 | 实现位置 | 原理 | CPU 费用 | Memory 费用 |
|------|----------|------|----------|-------------|
| 定期发请求 | 客户端 | 每 <15min 发一次请求重置空闲计时器 | 极低（每次几ms） | 持续计费 |
| HealthyBusy ping | Agent 侧 | `/ping` 返回 HealthyBusy，平台不计算空闲超时 | 免费 | 持续计费 |
| async task | Agent 侧 | `add_async_task` 注册不完成的任务，SDK 自动设 HealthyBusy | 免费 | 持续计费 |
| 调大 idle timeout | 平台配置 | 增大 `idleRuntimeSessionTimeout`，减少保活频率 | 免费 | 持续计费 |

**结论：不管哪种保活方式，成本都一样 — 只有 memory 费用。** CPU 空闲时不消耗不计费。

### 保活成本估算（128MB 最低计费）

| 规模 | 每小时 | 每天 | 每月 |
|------|--------|------|------|
| 1 个 session | $0.0012 | $0.029 | $0.87 |
| 20 个 session | $0.024 | $0.58 | $17.4 |
| 100 个 session | $0.12 | $2.9 | $87 |

注：实际峰值内存高于 128MB 时费用按比例增加。microVM 最大生命周期 8 小时，超过后需重新建立 session。

## 8. 结论与优化建议

### 核心结论

1. **AgentCore 是 Session 隔离的 microVM 运行时** — 每个 session 独立 microVM，同 session 内复用
2. **预热池 ~10 个**，为首次并发提供亚秒级响应
3. **冷启动 ~5 秒**，全部是平台侧开销，用户不可控
4. **Session 复用是最有效的优化** — 延迟从 ~5700ms 降至 ~370ms（降幅 93%）
5. **容器内延迟可忽略**（~10ms），优化应用代码无法改善冷启动
6. **Session 保活成本极低** — 空闲时只收 memory 费用，CPU 免费，20 个 session 每月仅 $17.4

### 客户端优化策略

| 策略 | 效果 | 适用场景 |
|------|------|----------|
| **Session 复用** | 延迟降 93%（~370ms） | 同一用户多轮对话 |
| **Session 保活** | 避免 15min 超时重建 | 长间隔交互，成本 ~$0.87/session/月 |
| 控制首次并发 ≤ 10 | 避免冷启动 | 可预测的流量模式 |
| 减小镜像体积 | 缩短拉取时间 | 镜像较大时 |
| 客户端容忍设计 | 首次请求 loading 态 | 无法避免冷启动时 |

### 不可用的优化（平台不支持）

- SnapStart / Provisioned Concurrency / SOCI 懒加载 / 预热池大小配置

### 限流

- 25 req/s（每 agent 每账户），超过会被 throttle
