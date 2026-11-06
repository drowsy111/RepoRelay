# RepoRelay 瞬态故障恢复修复报告

> **日期：**2026-11-05  
> **依据：**[瞬态故障恢复评估](TRANSIENT_FAILURE_RECOVERY_ASSESSMENT.md)及用户确认的 P0 范围  
> **范围：**P0-a 快照/授权瞬态分类与持久化重试、P0-b 阶段二人工重试 API、P0-c 测试/证据/审计/文档  
> **未包含：**模型自动重试、沙箱自动重试、`EXECUTION_INTERRUPTED` 自动重试、存量工单批量重放

## 1. 用户确认的实施口径

| 事项 | 决定 | 实现 |
|---|---|---|
| 重试默认值 | `max_attempts=3`、初始 10 秒、最大 300 秒、抖动 20%、单次调度上限 3600 秒 | 已写入 `RetryPolicy`，并显式写入现有三份执行策略文件 |
| 模型重试成本 | P0 只自动重试 GitHub；模型 5xx/超时直接转人工 | `ModelUnavailable` → `blocked / MODEL_UNAVAILABLE`，不自动重试 |
| 沙箱重试 | P1 完成 task_id 幂等清理前，沙箱网络失败只转人工 | 沙箱失败不自动重试；结果未知 → `SANDBOX_OUTCOME_UNKNOWN` |
| 租约中断 | `EXECUTION_INTERRUPTED` 保持 `blocked` 交人工 | `recover_expired_once` 的 phase2 分支未改 |
| 重新贴标签 | 本次不改 `ISSUE_ALREADY_HANDLED` 语义 | Router 未改 |
| 存量 blocked 工单 | 不批量自动重放，手册给出 SQL 和 API 命令 | 运行手册 7.1 节 |
| 告警 | 沿用本地告警接收器；耗尽和沙箱结果未知必须告警 | Worker 在事务提交后调用 `emit_alert`，转发到本地接收器 |

## 2. P0-a：错误分类与持久化重试

### 2.1 GitHub 快照/Issue 读取

`SnapshotSourceError` 新增机器可读属性：

```python
reason: str
retryable: bool
retry_after_seconds: int
upstream_status: int | None
```

`HTTPSSnapshotTransport` 现在返回 `SnapshotResponse`，携带 `Retry-After`、`X-RateLimit-Remaining`、`X-RateLimit-Reset`。分类规则：

| 场景 | 分类 | 处理 |
|---|---|---|
| DNS、连接失败、连接重置、读超时 | `GITHUB_NETWORK_UNAVAILABLE`，可重试 | 持久化退避重试 |
| HTTP 408 / 429 / 5xx | `GITHUB_API_UNAVAILABLE` / `GITHUB_RATE_LIMITED`，可重试 | 遵守 `Retry-After` |
| HTTP 403 且有限流头或 `rate_remaining=0` | `GITHUB_RATE_LIMITED`，可重试 | 按限流延迟重试；超过调度上限转人工 |
| HTTP 403 无限流证据 | `GITHUB_PERMISSION_DENIED`，永久 | 立即 `blocked` |
| HTTP 404 | `GITHUB_NOT_FOUND`，永久 | 立即 `blocked` |
| 非法重定向主机、非法 JSON、响应超限、SHA 非法 | 永久 | 立即 `blocked` |
| 安装令牌文件缺失/不可读 | `GITHUB_TOKEN_UNAVAILABLE`，永久 | 立即 `blocked`，不空转 |

### 2.2 GitHub 授权复核

Worker 不再把 `Decision.retryable` / `retry_after_seconds` 丢弃：`GITHUB_NETWORK_UNAVAILABLE`、`GITHUB_API_UNAVAILABLE`、限流和可重试的响应异常进入持久化重试；`GITHUB_TOKEN_UNAVAILABLE`、身份/仓库/Issue/权限拒绝仍立即 `blocked`。

### 2.3 持久化调度

瞬态失败在单个短事务内完成：

- 旧 Assignment → `failed / RETRY_<REASON>`；
- Ticket `running → queued / TRANSIENT_RETRY_SCHEDULED`；
- 新建 `Assignment(attempt_number + 1, queued, available_at = DB时钟 + 延迟)`；
- 写 `execution_error` Evidence（attempt、next_attempt、delay、upstream 状态/原因）；
- 写 `Audit(schedule_transient_retry)`。

调度通过 `_lock_valid_lease` 校验 owner/token/租约；失租不调度，交给现有 `recover_expired_once`。`run_number` 不变，`uq_assignment_attempt` 和 `uq_assignment_active_ticket` 继续生效，无数据库迁移。

达到上限：`blocked / <REASON>_EXHAUSTED`，写 `Audit(exhaust_transient_retry)` 并告警。上游 `Retry-After` 超过 `max_schedule_seconds`：`blocked / RETRY_DELAY_EXCEEDS_LIMIT` 并告警。`max_attempts=1` 时关闭自动重试，行为回到修复前。

### 2.4 模型与沙箱

- 模型：`ModelUnavailable` → `blocked / MODEL_UNAVAILABLE`；输出非法 → `blocked / MODEL_OUTPUT_INVALID`；均不自动重试。
- 沙箱：请求已发出但传输失败/响应不可读/5xx/429 视为结果未知 → `blocked / SANDBOX_OUTCOME_UNKNOWN` 并告警；明确 4xx 或安全校验失败 → `blocked / SANDBOX_UNAVAILABLE` 或其他终局原因，不自动重试。
- 沙箱重试和设备端 task_id 幂等清理仍属于 P1，未在本次实现。

## 3. P0-b：阶段二人工重试 API

`POST /tickets/{ticket_id}/retry` 在 `phase2_real_shadow` 下不再固定返回 409：

- Ticket 必须是 `blocked` 或 `failed`；
- 同一 Issue 不得存在另一个活动 Ticket；
- `expected_version` 必须匹配；
- `Idempotency-Key` 幂等；相同 key + 相同 payload 返回缓存，payload 变化返回 409；
- 模型后端 `disabled` 或无执行策略时返回 409 `REAL_EXECUTION_NOT_CONFIGURED`；
- 成功时复用同一 Ticket：`run_number += 1`，`queued / OPERATOR_RETRY`，新建 `attempt_number=1` 的 Assignment；
- 不在管理 API 事务内调用 GitHub；Worker 在新 attempt 开头重新授权；
- 写 `Audit(retry / RETRY_AUTHORIZED)`。

查询接口 `GET /tickets/{id}` 新增 phase2 `assignments` 历史（run、attempt、state、reason、available_at、lease_expires_at、时间戳）。

## 4. 告警

Worker 在失败事务提交后调用现有 `ops_alert.emit_alert`：

| 类型 | 触发 |
|---|---|
| `TRANSIENT_RETRY_EXHAUSTED` | 自动重试达到上限 |
| `TRANSIENT_RETRY_SCHEDULE_EXCEEDED` | 退避/`Retry-After` 超过调度上限 |
| `SANDBOX_OUTCOME_UNKNOWN` | 沙箱结果未知 |

`emit_alert` 新增可选的 Webhook Bearer 令牌（`REPORELAY_ALERT_WEBHOOK_TOKEN_FILE`），用于调用需要认证的本地告警接收器；接收器自身调用 `emit_alert` 时禁用转发，避免回环。告警发送失败只记录日志，不影响工单终局；Evidence/Audit 仍保留。

本地配置已补充：

```text
REPORELAY_ALERT_LOG_FILE=/var/log/reporelay/worker-alerts.jsonl
REPORELAY_ALERT_WEBHOOK_URL_FILE=/root/.config/reporrelay/creds/alert-webhook-url
REPORELAY_ALERT_WEBHOOK_TOKEN_FILE=/root/.config/reporrelay/creds/alert-token
```

告警地址文件内容为 `http://100.97.216.36:8090/alert`（`600`）。已用合成告警验证：`delivered=true`，接收器汇总日志 `/var/log/reporelay/alerts.jsonl` 可见记录。

## 5. 验收映射

| 编号 | 状态 | 证据 |
|---|---|---|
| G1 单次网络抖动自愈 | 通过（模拟传输） | 集成测试：首次 503、第二次成功，Ticket 最终 `shadow_completed` |
| G2 持续故障有界 | 通过 | 集成测试：3 次后 `SNAPSHOT_UNAVAILABLE_EXHAUSTED`，无第 4 个 Assignment |
| G3 永久错误不重试 | 通过 | 404/403 无限流/非法响应单元与集成测试，仅一条失败证据 |
| G4 退避正确 | 通过 | 单元测试：10/20/40/300、抖动 8–12、`Retry-After`、调度上限 |
| G5 持久化 | 通过 | 重试状态写入 Assignment；测试中由不同 Worker 名称领取后续 attempt |
| G6 人工恢复 | 通过 | 集成测试：200、`run_number+1`、幂等、版本冲突、Worker 重新执行 |
| G7 并发安全 | 通过 | 沿用租约/唯一索引；全量回归通过 |
| G8 可观测 | 通过 | Assignment 历史查询、Evidence 重试元数据、Audit 记录 |
| G9 安全 | 通过 | 重试重新授权；不写令牌/正文；告警只含 ID/原因/状态 |
| G10 兼容 | 通过 | 阶段一、发布器、后续事件、follower 全量回归通过；无迁移 |
| G11 告警 | 通过 | 合成告警 `delivered=true`；集成测试断言告警内容 |
| G12 10 张工单场景 | 通过 | 集成测试：1 张瞬态失败不影响其余 9 张，重试后完成 |

## 6. 验证结果

```text
uv run --no-sync --env-file .env.phase1.test pytest -q
322 passed, 1 warning
```

- 基线为 288 项；本次新增 34 项单元/集成测试。
- `ruff check src tests`：通过。
- `ruff format --check`：通过。
- `mypy src/reporelay`：通过（项目既有测试目录不在严格 mypy 范围内）。
- 告警接收器：合成 `TEST_TRANSIENT_RETRY_ALERT` 返回 `delivered=true`。
- 未执行真实 GitHub 断网实验；按评估要求，该实验需要单独授权。集成测试使用 fake transport 模拟网络抖动、5xx、限流和沙箱超时。

## 7. 运维注意事项

1. 代码部署后需重启 Worker 和 API 才能生效；无需数据库迁移。
2. 现有三份执行策略文件已显式写入 `retry`；若回滚，将 `retry.max_attempts` 设为 `1`。
3. 存量 `blocked` 工单不会自动重放；按运行手册 7.1 节逐张查询并调用人工重试 API。
4. `SANDBOX_OUTCOME_UNKNOWN` 在人工重试前必须先确认云端旧容器已清理。
5. 告警写入 Worker 本地日志并转发到本地接收器；接收器汇总日志是主要查询入口。
6. 模型和沙箱自动重试、task_id 幂等清理、`EXECUTION_INTERRUPTED` 自动重试仍为 P1，未在本次启用。
