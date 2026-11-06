# RepoRelay 阶段三运维手册

> **日期：**2026-11-05  
> **范围：**阶段三真实发布后的启停、令牌轮换、告警、备份恢复、保留期和故障处置。  
> **边界：**不包含自动合并、生产部署、多租户或任何写令牌的自动发布。  
> **仓库：**`drowsy111/agent-demo`；当前 `main` 为 `88e0dad58d134f28f8b972da82e8a1bcdbb3a00c`。

## 1. 服务清单与启停

| 服务 | 位置 | 启动/检查 |
|---|---|---|
| 阶段二 PostgreSQL | WSL，`127.0.0.1:55433` | `docker compose --env-file .env.phase2.local -f deploy/phase2.compose.yaml up -d`；`docker compose ... ps` |
| API | WSL，`100.97.216.36:8000` | `nohup uv run --no-sync --env-file .env.phase2.local uvicorn reporelay.api.app:app --host 100.97.216.36 --port 8000 >/tmp/reporelay-api.log 2>&1 &` |
| Router | WSL | `nohup uv run --no-sync --env-file .env.phase2.local reporelay-router >/tmp/reporelay-router.log 2>&1 &` |
| Worker | WSL | `nohup uv run --no-sync --env-file .env.phase2.local reporelay-worker >/tmp/reporelay-worker.log 2>&1 &`；真实执行前确认策略和凭证 |
| 告警接收器 | WSL，`100.97.216.36:8090` | `nohup uv run --no-sync python -m reporelay.ops_alert_receiver --host 100.97.216.36 --port 8090 --token-file /root/.config/reporrelay/creds/alert-token --log-file /var/log/reporelay/alerts.jsonl >/tmp/reporelay-alert-receiver.log 2>&1 &` |
| 云端沙箱 | 云服务器 | `systemctl status reporelay-sandbox`；监听 `100.96.157.2:9443` |
| 云端保活 | 云服务器 | `systemctl status reporelay-keepalive.timer`；每 30 秒检查控制面 `/readyz` 和沙箱服务 |

建议启动顺序：数据库 → API → Router/Worker → 告警接收器；迁移只由一个进程执行。WSL 或 Docker 重启后需手工确认上述进程。

## 2. 凭据轮换

### 2.1 发布写令牌（自动）

发布器 CLI 在执行 `--execute` 前会自动调用：

```bash
uv run --no-sync --env-file .env.phase2.local python -m reporelay.publisher_token
```

手工强制轮换：

```bash
uv run --no-sync --env-file .env.phase2.local python -m reporelay.publisher_token --force
```

行为：

- 使用发布 App `5622605` / 安装 `178802722` 和本地私钥签发；
- 默认在到期前 5 分钟刷新，未到期时复用；
- 校验安装、单仓库和 `contents: write`、`pull_requests: write`、`metadata: read`；
- 令牌写入 `publisher-installation-token`（`600`），元数据写入 `publisher-installation-token.json`（`600`）；
- 轮换写入 `operator-actions.log`，不记录令牌内容；
- 权限或仓库范围异常时停止，不自动降级。

### 2.2 只读令牌（人工受控）

阶段二只读令牌约 1 小时有效，由受控操作者重新签发。签发后：

- 仅覆盖 `drowsy111/agent-demo`，只读 Metadata/Issues/Contents/Pull requests/Checks；
- 写入 `/root/.config/reporrelay/creds/github-installation-token`，权限 `600`；
- 核验 `/installation/repositories` 的 `total_count=1` 和仓库 ID；
- 记录签发时间、到期时间和权限；
- Router/Worker 每次使用读取文件，不需要重启；过期后应停止新事件处理并重签。

## 3. 告警

告警写入 `/var/log/reporelay/alerts.jsonl`（`600`），字段包括时间、主机、类型、严重度和消息。

云端保活每 30 秒检查：

- 控制面 `http://100.97.216.36:8000/readyz`；
- 云端 `reporelay-sandbox` 服务状态。

失败时：

- `journalctl -u reporelay-keepalive` 记录；
- 通过 `reporelay-alert-send.py` 调用本地接收器，写入告警日志。

测试告警：

```bash
tailscale ssh root@100.96.157.2 \
  'python3 /usr/local/bin/reporelay-alert-send.py TEST_CLOUD_ALERT "test"'
tail -1 /var/log/reporelay/alerts.jsonl
```

已真实验证：API 停止时产生 `GATEWAY_HEALTH_FAILED`；WSL 告警日志可见。若需要 Slack/Discord/邮件分页，将 HTTPS webhook URL 放入权限 `600` 的文件，并设置 `REPORELAY_ALERT_WEBHOOK_URL_FILE`；`emit_alert` 会转发。当前未配置第三方分页。

### 3.1 瞬态重试告警

Worker 自动重试仅覆盖 GitHub 授权与快照/Issue 读取的网络瞬态错误。以下终局通过 `emit_alert` 写入本地日志并转发到本地告警接收器（`REPORELAY_ALERT_WEBHOOK_URL_FILE` + `REPORELAY_ALERT_WEBHOOK_TOKEN_FILE`）：

| 类型 | 触发条件 | 处置 |
|---|---|---|
| `TRANSIENT_RETRY_EXHAUSTED` | 达到 `retry.max_attempts` | 查证 GitHub 状态、令牌、仓库权限后人工重试 |
| `TRANSIENT_RETRY_SCHEDULE_EXCEEDED` | `Retry-After` 或退避超过 `max_schedule_seconds` | 等待限流窗口结束后人工重试 |
| `SANDBOX_OUTCOME_UNKNOWN` | 沙箱请求超时或响应不可读，旧任务可能仍在运行 | 先清理并确认容器终止，再人工重试 |

Worker 本地日志为 `/var/log/reporelay/worker-alerts.jsonl`，接收器汇总日志为 `/var/log/reporelay/alerts.jsonl`。查询：

```bash
grep -E 'TRANSIENT_RETRY_EXHAUSTED|TRANSIENT_RETRY_SCHEDULE_EXCEEDED|SANDBOX_OUTCOME_UNKNOWN' \
  /var/log/reporelay/alerts.jsonl
```

告警在数据库事务提交后发送；发送失败不会回滚工单，Evidence 和 Audit 仍保留。

## 4. 备份与恢复

备份（当前最终演练备份）：

```bash
mkdir -p secrets/backups/phase3-final-20261105
docker exec -u postgres reporelay-phase2-db-postgres-1 \
  pg_dump -U reporelay_phase2_admin -d reporelay_phase2 \
  -n reporelay_phase2 --no-owner --no-privileges \
  > secrets/backups/phase3-final-20261105/reporelay_phase2.sql
chmod 600 secrets/backups/phase3-final-20261105/reporelay_phase2.sql
```

2026-11-05 演练：恢复临时库得到 `ticket=10`、`subscription=3`、`operation=8`、`evidence=15`、`audit=128`，迁移版本 `0010_pr_evidence_validity`；与实时计数一致，临时库已删除。

恢复演练必须在临时数据库中进行，完成后删除临时库；不得删除 `reporelay-phase2-postgres-data` 卷或覆盖生产 schema。

## 5. 数据保留

- 事件/日志建议保留 7 天，审计建议 30 天；
- 运行只读报告：`psql -f deploy/retention_report.sql`；
- 当前只报告不删除；
- 只要 Webhook secret 仍被接受，不得删除 `event_fingerprint` 和 `issue_guard` 的防重记录。

## 6. GitHub Actions 与零信任边界

- 当前 `agent-demo` 没有 `.github` 或 `.github/workflows`（内容 API 返回 404）；
- 发布 App 没有 `Workflows: write`，只有 Contents/Pull requests 写和 Metadata 读；
- 如未来增加工作流，必须重新检查 `pull_request_target`、`workflow_run`、敏感密钥和第三方 Action SHA；
- `main` Ruleset 保持 Active：必须 PR、至少 1 人 Approve、禁止强推/删除、无 Bypass；
- RepoRelay 不调用合并接口，不自动合并。

## 7. 故障处置

**立即暂停：**未授权写操作、令牌疑似泄露、重复 PR、分支保护/审查可绕过、证据与合并树不一致、预算失控、告警通道失效。

处置顺序：

1. 停止新的发布和任务领取；
2. 停止并核对相关沙箱；
3. 保留脱敏审计和告警日志；
4. 轮换受影响令牌或私钥；
5. 核查 GitHub 实际分支、PR 和合并状态；
6. 修复并重新验证后再恢复。

未知结果必须先查询；无法唯一确认时阻塞，不盲目重试。PR head 变化会使 `evidence_valid=false`；人工仍可合并，但必须保留过期标记。

### 7.1 阶段二 blocked / failed 工单恢复

Worker 对 GitHub 授权和快照/Issue 读取的瞬态网络错误自动重试：默认 3 次（含首次），初始 10 秒、指数退避、上限 300 秒、抖动 20%，单次调度上限 3600 秒。模型调用、沙箱调用和 `EXECUTION_INTERRUPTED` 不自动重试，保持 `blocked` 交人工。

查询待恢复工单：

```sql
SELECT id, repository_id, issue_number, state, reason_code,
       run_number, version, updated_at
FROM ticket
WHERE execution_profile = 'phase2_real_shadow'
  AND state IN ('blocked', 'failed')
ORDER BY updated_at DESC;
```

查询某工单的 attempt 历史：

```sql
SELECT run_number, attempt_number, state, reason_code,
       available_at, lease_expires_at, created_at
FROM assignment
WHERE ticket_id = '<ticket-id>'
ORDER BY run_number, attempt_number;
```

通过认证 API 人工重试。该接口复用同一 Ticket、递增 `run_number`，只负责重新入队；Worker 会在新 attempt 开头重新执行完整 GitHub 授权：

```bash
TICKET_ID='<ticket-id>'
VERSION='<ticket-version>'
curl -fsS -X POST "http://100.97.216.36:8000/tickets/$TICKET_ID/retry" \
  -H "Authorization: Bearer $(tr -d '\r\n' < /root/.config/reporrelay/creds/phase2-github-operator-token)" \
  -H "Idempotency-Key: manual-retry-$TICKET_ID-$(date +%s)" \
  -H "Content-Type: application/json" \
  -d "{\"expected_version\": $VERSION}"
```

- `expected_version` 必须与查询结果一致；版本冲突返回 409。
- 相同 `Idempotency-Key` 和相同 payload 返回缓存结果；payload 变化返回 409。
- 模型后端为 `disabled` 或没有执行策略时返回 409 `REAL_EXECUTION_NOT_CONFIGURED`，先修复配置。
- 存量 blocked 工单不批量自动重放；逐张确认 `reason_code` 后执行。
- 对 `SANDBOX_OUTCOME_UNKNOWN`，先确认云端旧容器已清理，再人工重试。
- 自动重试可通过执行策略 `retry.max_attempts=1` 关闭，行为回到修复前。

### 7.2 重构任务（agent:refactor）

阶段二支持重构/性能优化任务，标签默认为 `agent:refactor`，可通过 `REPORELAY_REFACTOR_TRIGGER_LABEL` 修改；该标签必须与 `REPORELAY_TRIGGER_LABEL` 不同，且只在阶段二生效。

判定规则：

- 沙箱基线测试必须通过（exit code `0`）；
- 沙箱候选测试必须通过（exit code `0`）；
- 基线/候选树摘要必须与 Worker 计算值一致；
- 补丁必须非空，且通过允许/禁止路径检查。

结果：

| 场景 | Ticket 结果 | Operation |
|---|---|---|
| 基线通过 + 候选通过 + 补丁非空 | `shadow_completed / REFACTOR_NEEDS_HUMAN_REVIEW`，`result=refactor_needs_human_review` | `create_pull_request / planned` |
| 基线失败 | `failed / REFACTOR_BASELINE_FAILED` | 无 |
| 候选失败 | `failed / REFACTOR_CANDIDATE_FAILED` | 无 |

发布器已支持 `refactor_needs_human_review`：它要求基线 Evidence 为 `passed`、候选 Evidence 为 `passed`，其余补丁/树摘要/路径检查与普通修复一致，并生成标题为 `[RepoRelay] Refactor issue #N` 的 PR 草案。

注意：重构任务的基线测试本来就应该通过，因此不会产生 `NOT_REPRODUCED`；若出现 `REFACTOR_BASELINE_FAILED`，先检查目标仓库测试环境是否本身为绿色。

### 7.3 死循环与基线超时（agent:fix）

普通修复任务的基线测试可能因死循环而**超时**，而不是正常失败。Worker 现在把这种情况视为有效复现：

- 基线 Evidence：`status=timeout`、`exit_code=None`、`detail.timed_out=true`；
- 候选 Evidence：`passed`、exit `0`、`detail.baseline_timed_out=true`；
- Ticket：`shadow_completed / CANDIDATE_NEEDS_HUMAN_REVIEW`；
- Operation：`create_pull_request / planned`；
- 发布器接受该基线证据，PR 正文标注 `timed out (reproduced)`。

限制：

- 仅 `agent:fix` 生效；`agent:refactor` 仍要求基线测试通过；
- 候选测试超时仍直接 `SANDBOX_TIMEOUT`；
- 候选测试必须通过，树摘要和补丁检查不变；
- 人工审阅时必须确认超时由目标缺陷导致，而不是测试环境过慢。

## 8. P12 验收证据

- 写令牌轮换：`rotated` 后再次调用返回 `valid`，不重复签发；
- 只读令牌轮换：安装权限 `pull_requests: read`、`checks: read` 已生效；
- 告警：云端到 WSL 的测试告警和真实 `GATEWAY_HEALTH_FAILED` 均已写入告警日志；
- 备份恢复：计数一致，迁移版本 `0010`；
- Actions：无工作流，发布 App 无 Workflows 写权限；
- 运行手册：本文件；
- 测试：全量 **277 项通过**，Ruff、mypy 通过。
