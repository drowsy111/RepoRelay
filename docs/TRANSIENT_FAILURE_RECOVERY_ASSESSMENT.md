# RepoRelay 瞬态故障恢复与阶段二工单重试缺陷修复评估

> **评估日期：**2026-11-05  
> **评估对象：**阶段二真实执行中，GitHub 授权、快照/Issue 拉取、模型或沙箱调用遇到网络瞬态故障时，工单被永久标记为 `blocked`，且阶段二没有可用的工单重试路径。  
> **评估时状态：**仅完成代码核验和方案评估；**未修改代码、未写数据库、未连接 GitHub/模型/沙箱、未创建分支/提交/PR**。本文是修复前评估，不是开始实施的授权。  
> **依据：**`worker.py`、`github_snapshot.py`、`github_readonly.py`、`model.py`、`remote_sandbox.py`、`management.py`、`router.py`、`models.py`，以及[阶段二验收结果](./PHASE_2_ACCEPTANCE_RESULTS.md)、[阶段三构建报告](./PHASE_3_BUILD_REPORT_2026-11-05.md)。

## 1. 评估结论

**这是一个 P0 生产阻断缺陷，结论是必须修复后才能把真实执行链路用于生产。**

当前行为可以概括为：

```text
一次短暂的网络抖动
  → SnapshotSourceError（不区分瞬态/永久）
  → _ExecutionFailure("SNAPSHOT_UNAVAILABLE")（默认目标 BLOCKED）
  → Ticket blocked + Assignment blocked + execution_error Evidence
  → 没有自动重试；没有阶段二工单重试 API；重新贴标签被 ISSUE_ALREADY_HANDLED 拦截
  → 工单永久停留，直到人工改库
```

这不是单个异常分支的问题，而是三处设计缺口叠加：

1. **错误分类缺失**：快照客户端把所有获取失败折叠成同一个 `SnapshotSourceError`，Worker 无法知道“网络闪断”和“仓库被删除/权限被收回”的区别。
2. **执行级重试缺失**：阶段二的 Worker 没有 attempt 级重试；`recover_expired_once` 只处理过期租约，不处理 `blocked` 工单。
3. **人工恢复入口缺失**：阶段二的 `POST /tickets/{id}/retry` 直接返回 409，重新贴标签也不会创建新工单。

**推荐方案：**采用“**可持久化的有界执行重试 + 阶段二人工重试 API + 明确错误分类**”。

- 不新增数据库表或列，复用现有 `Assignment.attempt_number`、`Assignment.available_at`、`Ticket.run_number` 和状态机；
- 重试是持久化的：Worker 进程崩溃或重启后，新的 Assignment 仍会按 `available_at` 被领取；
- 重试有界、带指数退避和抖动，并遵守 GitHub `Retry-After`；
- 只有明确可重试的瞬态错误才自动重试；安全错误、路径/树校验失败、确定性测试失败不重试；
- 阶段二 `blocked` / `failed` 工单可以通过现有管理 API 人工重试，复用同一 Ticket，递增 `run_number`；
- 阶段一模拟、发布器、PR 后续事件的行为不变。

**工作量估计：**P0 修复约 2–3 个开发日，P0+P1（模型/沙箱瞬态重试、告警与运维加固）约 4–6 个开发日，含测试和文档。**建议在进入生产前完成 P0，并为 P1 明确验收或风险接受。**

---

## 2. 缺陷复现与当前行为

### 2.1 触发路径（以“拉代码时网络抖动”为例）

假设 10 张工单正在排队/执行，其中 1 张在 Worker 的 `_process_real_shadow` 中拉取快照失败：

1. Worker 已通过 `claim_next` 获得 Assignment 租约（`worker.py:79`），Ticket 为 `running`；
2. Worker 重新授权通过后，调用 `GitHubSnapshotClient.resolve_base_sha()` / `fetch_snapshot()` / `fetch_issue_text()`（`github_snapshot.py:91`、`:150`、`:120`）；
3. 网络抖动或 GitHub 返回 5xx/429，客户端抛出 `SnapshotSourceError`（`github_snapshot.py:24`）；
4. `_process_real_shadow` 捕获后统一转成 `_ExecutionFailure("SNAPSHOT_UNAVAILABLE")`（`worker.py:838-839`）；
5. `_ExecutionFailure` 默认目标状态是 `TicketState.BLOCKED`（`worker.py:376-380`）；
6. `_finalize_real_lease` 写入：
   - Assignment：`state=blocked`、`reason_code=SNAPSHOT_UNAVAILABLE`；
   - Ticket：`running → blocked`、`reason_code=SNAPSHOT_UNAVAILABLE`；
   - `Evidence(kind="execution_error", status="error", exit_code=None, detail={"reason": "SNAPSHOT_UNAVAILABLE"})`；
   - `Audit(action="fail_real_assignment", reason_code="SNAPSHOT_UNAVAILABLE")`；
7. Worker 返回主循环，继续领取下一张工单；其余 9 张不受影响；
8. 这张工单从此不再被任何自动流程处理。

### 2.2 当前最终状态

| 对象 | 状态 | 后续自动处理 |
|---|---|---|
| `EventInbox` | `processed` | 无；Router 不重新扫描已处理事件 |
| `Ticket` | `blocked / SNAPSHOT_UNAVAILABLE` | 无 |
| `Assignment` | `blocked / SNAPSHOT_UNAVAILABLE` | `recover_expired_once` 只扫描 `running` 且租约过期，不会处理 |
| 其他 9 张工单 | 正常排队/执行 | 不受影响 |
| 同一 Issue 的新标签事件 | 接收后记为 `ignored / ISSUE_ALREADY_HANDLED` | 不创建新工单 |

### 2.3 影响范围

- **单张工单永久卡住**：网络恢复后不会自愈，工单和对应 Issue 一直占用活动工单唯一索引；
- **人工恢复成本高**：没有 API 入口，只能改数据库或写临时脚本；
- **生产不可接受**：网络抖动是最常见的日常故障，任何一次抖动都可能把正常工单变成永久 `blocked`；
- **误报/漏处理**：`SNAPSHOT_UNAVAILABLE` 同时覆盖“临时 5xx”和“仓库已删除/令牌失效”，运维无法仅凭原因码判断该等待还是该修配置；
- **容量泄漏**：每出现一张无法恢复的 `blocked` 工单，就永久占用该 Issue 的一个活动工单名额。

### 2.4 为什么现有机制没有兜住

| 现有机制 | 为什么不起作用 |
|---|---|
| Worker 心跳/租约 | 租约在失败时仍然有效，`_finalize_real_lease` 正常提交结果；这不是失租问题 |
| `recover_expired_once` | 只扫描 `Assignment.state="running"` 且 `lease_expires_at <= now`（`worker.py:267`）；已 `blocked` 的 Assignment 不在范围 |
| `max_attempts` | 只用于 Router 授权重试和阶段一租约过期重排；阶段二执行失败不经过这条路径 |
| 重新贴触发标签 | `_record_decision` 发现该 Issue 已有 Ticket，或 `IssueGuard.generation > 0`，直接返回 `ISSUE_ALREADY_HANDLED`（`router.py:111-123`） |
| `POST /events/{id}/retry-authorization` | 只处理 `EventInbox.state="blocked"` 的授权事件；该事件早已 `processed` |
| `POST /tickets/{id}/retry` | 阶段二分支直接返回 `409 {"detail": "real shadow execution is not configured"}`（`management.py:153`） |
| 发布器 | `PublishGate` 只接受 `shadow_completed`；`blocked` 工单不会被发布，也不会被修复 |

---

## 3. 根因分析

| 编号 | 根因 | 代码位置 | 后果 |
|---|---|---|---|
| R1 | 快照/Issue 客户端不暴露错误属性，所有失败折叠成 `SnapshotSourceError` | `github_snapshot.py:24`、`:91-190` | Worker 无法区分瞬态和永久失败 |
| R2 | Worker 捕获后统一映射为 `SNAPSHOT_UNAVAILABLE`，默认 `BLOCKED` | `worker.py:838-839`、`:376-380` | 网络抖动被当成终局失败 |
| R3 | 阶段二没有执行级 attempt 重试；只有租约过期恢复 | `worker.py:267-337`、`:874-926` | `blocked` 不会重新入队 |
| R4 | 阶段二工单重试 API 未实现 | `management.py:145-158`、`:307-366` | 运维无法通过受审计接口恢复 |
| R5 | 重新贴标签不会创建新工单代次 | `router.py:111-123` | 常用的人工恢复手段失效 |
| R6 | 模型/沙箱客户端同样不区分瞬态与永久失败 | `model.py:147-152`、`remote_sandbox.py:104-109` | 同类缺陷在模型和沙箱环节重复出现 |
| R7 | 重试调度没有审计/证据/告警约定 | 全链路 | 即使补了重试，运维也无法观察重试次数、原因和耗尽点 |

---

## 4. 修复目标与非目标

### 4.1 目标

1. **瞬态失败可自愈**：GitHub 授权、快照/Issue 拉取、模型调用遇到明确的瞬态错误时，自动在有限次数内重试；
2. **重试持久化**：重试状态写入数据库，Worker 崩溃、重启或多 Worker 环境下都不会丢失；
3. **错误可分类**：瞬态、永久、安全拒绝、确定性测试失败分开处理，避免“该重试的不重试、不该重试的乱重试”；
4. **人工可恢复**：阶段二 `blocked` / `failed` 工单可以通过认证、幂等、带版本检查的 API 重试；
5. **可观测**：每次失败/重试/耗尽都有 Evidence 和 Audit，工单详情能看出当前 attempt、下次重试时间和失败原因；
6. **不扩大攻击面**：重试时必须重新做 Worker 侧授权；安全错误、路径校验错误、树摘要不匹配绝不自动重试；
7. **不改变既有契约**：阶段一模拟、发布器门槛、PR 后续事件、数据库迁移历史不受影响。

### 4.2 非目标

- 不做无限重试；不自动合并 PR，不自动发布；
- 不在本次修复中改变“重新贴标签是否创建新工单代次”的产品语义（见第 13 节开放问题）；
- 不引入外部工作流引擎/消息队列；
- 不解决 Router 侧的 GitHub 授权重试（现有实现已具备安装级串行、退避和人工重试）；
- 不承诺网络分区期间的强一致；只保证有界、可审计、可恢复。

---

## 5. 方案选项

### 方案 A：Worker 进程内即时重试

在 `_process_real_shadow` 内对快照/模型/沙箱调用做短循环重试（例如 3 次、每次 sleep 1–5 秒）。

**优点：** 改动小；对亚秒级抖动最快恢复；不需要新 Assignment。

**缺点：** 重试期间仍占用 Worker 和租约；退避时间一长就阻塞其他工单；进程崩溃会丢失重试状态；不满足持久化要求。**不推荐作为主方案。**

### 方案 B：持久化 Assignment 重试（推荐）

瞬态失败时，在事务内把当前 Assignment 置 `failed`，Ticket 回到 `queued`，创建一条 `attempt_number + 1` 的新 Assignment，并设置 `available_at = now + 退避`。Worker 立即释放去处理其他工单；任意 Worker 在到期后领取新 Assignment。

**优点：**

- 复用现有队列、租约、状态机和唯一索引；
- 持久化、跨进程、跨重启；
- 不阻塞 Worker；
- 可通过 `attempt_number` 和 `max_attempts` 严格限界；
- 不需要数据库迁移。

**缺点：**

- 每次重试从头执行流水线；发生在模型/沙箱阶段的重试会重复前面的步骤（模型成本和结果一致性需要额外设计）；
- 需要仔细处理租约校验、旧 Assignment 状态和沙箱清理。

### 方案 C：独立重试调度器/工作流引擎

引入独立进程或外部工作流管理重试。

**优点：** 与 Worker 解耦，支持复杂策略。

**缺点：** 对当前项目明显过度设计；新增运维面；与现有数据库队列重复。**不推荐。**

### 推荐

**方案 B 为主，辅以 4.1 的错误分类和阶段二人工重试 API。**  
不在 Worker 内做长时间 sleep；如确实需要吸收极短抖动，可在传输层做**一次**无状态快速重试，但必须仍然由持久化重试兜底。

---

## 6. 推荐方案详细设计

### 6.1 总体流程

```text
Worker 执行 _process_real_shadow
  │
  ├─ 成功 → _finalize_real_lease（现有逻辑）
  │
  └─ _ExecutionFailure
       ├─ retryable = false
       │    └─ 现有 BLOCKED/FAILED 终局（安全错误、确定性失败等）
       │
       └─ retryable = true
            ├─ attempt_number >= retry.max_attempts
            │    └─ Ticket blocked / <REASON>_EXHAUSTED
            │       + execution_error Evidence + Audit
            │
            └─ attempt_number < retry.max_attempts
                 └─ 单事务：
                    - 旧 Assignment → failed / RETRY_<REASON>
                    - Ticket running → queued / TRANSIENT_RETRY_SCHEDULED
                    - 新建 Assignment(attempt+1, queued, available_at=now+delay)
                    - execution_error Evidence（含 retry 元数据）
                    - Audit schedule_transient_retry
                 └─ Worker 继续处理其他工单
```

### 6.2 错误分类矩阵

**原则：默认不重试；只有明确归类为瞬态、且操作幂等或风险可控的错误才重试。**

#### 6.2.1 GitHub 授权复核（Worker 内）

Worker 当前调用 `evaluate_github()` 后，只把 `outcome != accepted` 转成 `PERMISSION_UNAVAILABLE` 或 `CURRENT_POLICY_DENIED`，丢掉了 `Decision.retryable` 和 `Decision.retry_after_seconds`（`worker.py:747-755`）。修复后应保留这两个字段。

| 结果/原因 | 分类 | 处理 |
|---|---|---|
| `GITHUB_NETWORK_UNAVAILABLE` | 瞬态 | 按退避重试 |
| `GITHUB_API_UNAVAILABLE`（5xx） | 瞬态 | 按退避重试 |
| `GITHUB_RATE_LIMITED` / `GITHUB_FORBIDDEN_OR_RATE_LIMITED` | 瞬态 | 遵守 `Retry-After` / reset |
| `GITHUB_RESPONSE_INVALID` / `GITHUB_RESPONSE_TOO_LARGE` | 瞬态但有界 | 最多按普通预算重试 |
| `GITHUB_TOKEN_UNAVAILABLE` | 永久（需运维） | 直接 blocked，不自动重试，避免空转 |
| `GITHUB_IDENTITY_MISMATCH`、`PERMISSION_DENIED`、标签撤销、Issue 关闭等 | 永久/安全 | 直接 blocked |
| 本地策略拒绝 | 永久 | 直接 blocked |

#### 6.2.2 GitHub 快照 / Issue 拉取

需要给 `SnapshotSourceError` 增加机器可读属性：

```python
class SnapshotSourceError(RuntimeError):
    reason: str                 # e.g. GITHUB_API_UNAVAILABLE
    retryable: bool
    retry_after_seconds: int
    upstream_status: int | None
```

传输层（`HTTPSSnapshotTransport`）需要像 `github_readonly` 一样返回 `Retry-After`、`X-RateLimit-Remaining`、`X-RateLimit-Reset`，否则无法正确分类 403。

| 场景 | 分类 | 处理 |
|---|---|---|
| DNS/连接失败、连接重置、读超时 | 瞬态 | 退避重试 |
| HTTP 408 / 429 | 瞬态 | 按退避，遵守 `Retry-After` |
| HTTP 500 / 502 / 503 / 504 | 瞬态 | 退避重试 |
| HTTP 403 且带限流头或 `rate_remaining=0` | 瞬态 | 按限流延迟重试；超过调度上限则人工处理 |
| HTTP 403 无任何限流证据 | 永久 | blocked（权限/令牌问题） |
| HTTP 404 | 永久 | blocked（仓库/Issue/分支不存在） |
| 非法重定向目标、非允许主机 | 永久/安全 | blocked |
| JSON 解析失败、响应超限、SHA 非法 | 永久 | blocked |
| 快照归档校验失败（路径穿越、链接、特殊文件、大小超限） | 永久/安全 | blocked |
| 安装令牌文件缺失/不可读/格式非法 | 永久（需运维） | blocked |

#### 6.2.3 模型调用

| 场景 | 分类 | 处理 |
|---|---|---|
| 连接失败、超时、`OSError` / `HTTPException` | 瞬态 | 有界重试 |
| HTTP 408 / 429 / 5xx | 瞬态 | 有界重试；429 遵守 `Retry-After` |
| HTTP 400 / 401 / 403 / 404 | 永久 | blocked（配置/凭据/模型名问题） |
| 响应过大、JSON 非法、choices/message 结构异常 | 瞬态但有界 | 可重试；超过预算则 blocked |
| 模型输出不是合法补丁 JSON / 路径非法 / 超大小 | 永久（输出质量） | 直接失败，不自动重试 |
| `ModelOutputInvalid`（输入文件超限、无文件等） | 永久 | 直接失败 |

> **成本约束：** 模型重试会产生额外 token 费用。P0 建议只对 `ModelUnavailable`（传输/5xx/429）重试；`ModelOutputInvalid` 不自动重试。若要把模型输出质量也纳入重试，必须在策略中单独开关并设置更小的预算。

#### 6.2.4 沙箱调用

沙箱是最需要谨慎的阶段，因为“请求超时”可能意味着任务仍在云端执行。

| 场景 | 分类 | 处理 |
|---|---|---|
| 连接建立失败、DNS/TLS 失败、明确的 503 | 瞬态 | 清理旧任务后重试 |
| HTTP 429 | 瞬态 | 退避后重试 |
| HTTP 5xx（服务端错误） | 瞬态 | 清理后重试 |
| HTTP 4xx（任务格式/策略错误） | 永久 | blocked |
| 请求已发出但响应超时/读取失败 | **结果未知** | 先 `cleanup(task_id)`；清理成功才允许重试，否则 blocked 交人工 |
| 响应 JSON 非法/结构异常 | 瞬态但有界 | 重试或 blocked |
| 基线/候选树摘要不匹配、补丁哈希不匹配 | 永久/安全 | blocked，不重试 |
| 沙箱内测试 `timed_out` | 确定性执行结果 | 不自动重试；blocked 交人工 |
| `cancelled`（心跳丢失） | 租约问题 | 不重试；由恢复流程处理 |

**沙箱重试的额外要求：**

- 重试前必须调用 `RemoteSandboxClient.cleanup(str(ticket_id))`，清理可能仍在运行的旧容器；
- 服务端 `execute` 使用 `task_id` 作为 Docker 标签（`deploy/remote_sandbox/agent.py:439-441`），同一 `task_id` 并发执行会互相覆盖 `_active` 状态。P1 应在服务端增加“同一 task_id 正在执行时拒绝/先清理”的幂等保护；
- 如果无法确认旧任务已终止，不得自动重试，转 `blocked / SANDBOX_OUTCOME_UNKNOWN` 交人工。

### 6.3 重试预算与退避

建议在 `ExecutionPolicy` 中新增可选的 `retry` 配置（现有策略解析器不拒绝未知字段，向后兼容）：

```json
{
  "retry": {
    "max_attempts": 3,
    "initial_delay_seconds": 10,
    "max_delay_seconds": 300,
    "jitter_ratio": 0.2,
    "max_schedule_seconds": 3600
  }
}
```

- `max_attempts`：**总尝试次数**（含第一次），取值 1–10；`1` 表示关闭自动重试；
- `initial_delay_seconds`：第一次重试的基础延迟，默认 10 秒；
- `max_delay_seconds`：指数退避上限，默认 300 秒；
- `jitter_ratio`：抖动比例，默认 ±20%，避免多 Worker 同时重试形成尖峰；
- `max_schedule_seconds`：单次可接受的最大调度延迟；超过则不再排队，转 blocked 交人工（防止 `Retry-After` 把工单挂起数小时）。

计算（`attempt` 为失败的那次尝试编号，从 1 开始）：

```text
base = min(initial_delay_seconds * 2 ** (attempt - 1), max_delay_seconds)
delay = round(base * uniform(1 - jitter_ratio, 1 + jitter_ratio))
if upstream_retry_after is not None:
    delay = max(delay, upstream_retry_after)
if delay > max_schedule_seconds:
    → blocked / RETRY_DELAY_EXCEEDS_LIMIT
```

示例（无上游 `Retry-After`，jitter 关闭便于理解）：

| 失败尝试 | 延迟 | 说明 |
|---|---|---|
| 第 1 次 | 10 秒 | 吸收常见网络抖动 |
| 第 2 次 | 20 秒 | 第二次重试 |
| 第 3 次 | — | 达到 `max_attempts=3`，转 blocked / `..._EXHAUSTED` |

时间基准必须使用数据库时钟（Worker 已有 `_database_time()`），避免 Worker 主机时钟漂移。

### 6.4 数据模型与状态机（无需迁移）

复用现有字段：

| 字段 | 用途 |
|---|---|
| `Assignment.attempt_number` | 当前 run 内的第几次尝试；自动重试递增 |
| `Assignment.available_at` | 下次可领取时间；重试退避写在这里 |
| `Assignment.state` | 旧尝试置 `failed`，新尝试 `queued` |
| `Assignment.reason_code` | `RETRY_SNAPSHOT_UNAVAILABLE` 等 |
| `Ticket.state` | `running → queued`（状态机允许，`domain.py:24-31`） |
| `Ticket.run_number` | 自动重试不递增；人工重试递增 |
| `Ticket.reason_code` | `TRANSIENT_RETRY_SCHEDULED` / `<REASON>_EXHAUSTED` |
| `Ticket.version` | 每次状态转换递增，供管理 API 做乐观并发 |
| `Evidence.detail` | 记录 attempt、延迟、上游状态、是否可重试 |
| `Audit` | 记录 `schedule_transient_retry` / `exhaust_transient_retry` |

**约束仍然成立：**

- `uq_assignment_attempt (ticket_id, run_number, attempt_number)` 保证 attempt 不重复；
- `uq_assignment_active_ticket` 只覆盖 `queued/running`，旧 `failed` 不占用，新 `queued` 占用，同一时刻仍只有一个活动 Assignment；
- `uq_ticket_active_issue` 保证同一 Issue 只有一个活动 Ticket；
- 不需要新增 migration。

**示例状态序列：**

```text
Ticket T (run_number=1)
├─ Assignment A1 (attempt=1) running
│    └─ 瞬态失败 → failed / RETRY_SNAPSHOT_UNAVAILABLE
│                   Ticket → queued / TRANSIENT_RETRY_SCHEDULED
│                   Assignment A2 (attempt=2, queued, available_at=now+10s)
├─ A2 running → 成功 → Ticket shadow_completed
└─ 若 A2 再次瞬态失败且 max_attempts=3
     ├─ A2 → failed，A3(attempt=3, queued, now+20s)
     └─ A3 失败 → Ticket blocked / SNAPSHOT_UNAVAILABLE_EXHAUSTED
```

### 6.5 Worker 调度实现

建议改动点：

1. **扩展 `_ExecutionFailure`**（`worker.py:376`）：

   ```python
   class _ExecutionFailure(RuntimeError):
       def __init__(self, reason, target=TicketState.BLOCKED, *,
                    retryable=False, retry_after_seconds=0):
           ...
   ```

2. **保留上游错误属性**：在 `_process_real_shadow` 的 `except` 分支中，把 `SnapshotSourceError`、`ModelUnavailable`、`RemoteSandboxError` 的 `retryable` / `retry_after_seconds` 带入 `_ExecutionFailure`；授权失败则从 `Decision.retryable` / `Decision.retry_after_seconds` 带入。

3. **新增 `_finalize_transient_retry`**（或扩展 `_finalize_real_lease`）：

   ```text
   with Session(engine) as session, session.begin():
       locked = _lock_valid_lease(session, lease)
       if locked is None: discard; return True
       assignment, ticket = locked
       校验 profile
       if assignment.attempt_number >= retry.max_attempts:
           assignment.state = "failed"
           assignment.reason_code = f"{reason}_EXHAUSTED"[:64]
           ticket.base_sha = base_sha
           transition_ticket(ticket, BLOCKED, f"{reason}_EXHAUSTED"[:64])
           写入 execution_error Evidence
           Audit exhaust_transient_retry
       else:
           delay = calculate_delay(assignment.attempt_number, retry_after)
           if delay is None:  # 超过 max_schedule_seconds
               transition_ticket(ticket, BLOCKED, "RETRY_DELAY_EXCEEDS_LIMIT")
               ... blocked ...
           else:
               assignment.state = "failed"
               assignment.reason_code = f"RETRY_{reason}"[:64]
               ticket.base_sha = base_sha
               transition_ticket(ticket, QUEUED, "TRANSIENT_RETRY_SCHEDULED")
               session.add(Assignment(
                   ticket_id=ticket.id,
                   run_number=ticket.run_number,
                   attempt_number=assignment.attempt_number + 1,
                   state="queued",
                   lease_token=0,
                   available_at=_database_time(session) + timedelta(seconds=delay),
               ))
               写入 execution_error Evidence（含 retry 元数据）
               Audit schedule_transient_retry
   ```

4. **沙箱清理**：如果失败阶段是沙箱，在提交重试事务后（或之前）尽力调用 `RemoteSandboxClient.cleanup(str(ticket_id))`；清理失败时不自动重试，转 `blocked / SANDBOX_OUTCOME_UNKNOWN`。

5. **心跳与租约**：重试调度仍然通过 `_lock_valid_lease` 校验 owner/token/过期时间；如果租约已失效，不写重试，交给 `recover_expired_once`。重试调度本身是短事务，不持有网络调用。

6. **不改变 `claim_next`**：新 Assignment 的 `available_at` 未来时间会让 `claim_next` 自然排队；`order_by(created_at, id)` 保证重试工单排在正常工单之后，避免重试抢占。

### 6.6 阶段二人工重试 API

**现状：** `management.manage_ticket` 在阶段二对 `retry` 直接返回 409（`management.py:153`）。这是本缺陷的第二大人为阻塞点。

**设计：**

1. 放开阶段二的 `action="retry"`，但**不在管理 API 事务内调用 GitHub**（避免重演 Router 曾经的事务内网络调用问题）。人工重试只负责把工单重新入队，Worker 在执行时会重新做完整授权；
2. 保留现有条件：
   - Ticket 必须是 `blocked` 或 `failed`；
   - 同一 Issue 不能有另一个活动 Ticket；
   - `expected_version` 必须匹配；
   - `Idempotency-Key` 幂等，同一 key + 同一 payload 返回缓存结果，payload 变化返回 409；
3. 阶段二额外检查：
   - 若 `REPORELAY_MODEL_BACKEND=disabled` 或没有 `execution_policy`，返回 409 `REAL_EXECUTION_NOT_CONFIGURED`，避免产生必然再次阻塞的工单；
4. 成功时：
   - `ticket.run_number += 1`；
   - `transition_ticket(ticket, QUEUED, "OPERATOR_RETRY")`；
   - 新建 `Assignment(run_number=新值, attempt_number=1, state=queued, available_at=now)`；
   - 写 `Audit(action="retry", reason_code="RETRY_AUTHORIZED")`；
5. **存量 blocked 工单**：部署后可以直接用这个 API 恢复，不需要数据迁移或自动重放。自动重放存量工单风险较高（可能重复模型费用/沙箱任务），建议由运维逐张确认。

### 6.7 可观测性

- **Audit**：新增 `schedule_transient_retry`、`exhaust_transient_retry`；
- **Evidence**：每次失败/重试写一条 `execution_error`，`detail` 至少包含：
  ```json
  {
    "reason": "SNAPSHOT_UNAVAILABLE",
    "retryable": true,
    "attempt": 1,
    "next_attempt": 2,
    "delay_seconds": 10,
    "upstream_status": 503,
    "retry_after_seconds": 0
  }
  ```
  不写令牌、URL 查询、响应正文或仓库内容；
- **Ticket 查询**：建议在 `queries.ticket_details` 中增加 Assignment 历史（`attempt_number`、`state`、`reason_code`、`available_at`、`lease_expires_at`），让运维不用直接查库就能看到重试计划；
- **告警**：对 `<REASON>_EXHAUSTED`、`RETRY_DELAY_EXCEEDS_LIMIT`、`SANDBOX_OUTCOME_UNKNOWN` 的 blocked 工单做定时查询/告警；可复用 `ops_alert` 的本地日志和 webhook，但不要把告警调用放进 Worker 的数据库事务；
- **日志**：结构化记录 `ticket_id`、`attempt`、`reason`、`delay_seconds`、`upstream_status`，不记录凭据和代码正文。

### 6.8 安全与边界

- **每次重试都重新授权**：Worker 的 `evaluate_github` 必须在每个 attempt 开头执行，不能复用上一次的授权结论；权限撤销会在下一次 attempt 生效；
- **不重试安全类错误**：路径穿越、树摘要不匹配、补丁路径不允许、身份不匹配、令牌范围错误等永久失败，避免重试掩盖攻击或配置错误；
- **不把令牌/私钥/正文写入 Evidence/日志**：错误详情只保留状态码和原因码；
- **不自动发布**：重试成功仍然只产生 `shadow_completed`，是否创建 PR 继续由 `PublishGate` 和人工发布器决定；
- **限界**：`max_attempts`、`max_delay_seconds`、`max_schedule_seconds` 都有硬上限，且由受限的执行策略文件控制，不能被 Issue 内容或模型输出修改。

### 6.9 与现有模块的兼容性

| 模块 | 影响 |
|---|---|
| 阶段一模拟 | 无变化；`process_once` 的 phase1 分支不经过新重试逻辑 |
| Router | 无变化；授权重试仍按 `max_attempts` 和安装级暂停工作 |
| 发布器 | 无变化；只消费 `shadow_completed`；重试过程不创建 `Operation` |
| PR 后续事件 | 无变化；`process_followup_once` 不涉及 execution attempt |
| 数据库 | **不需要 migration**；复用现有字段和约束 |
| API | 仅扩展阶段二 `retry` 分支；查询接口可选增加 Assignment 历史 |
| 告警/运维 | 新增重试耗尽告警项；运行手册补恢复步骤 |

---

## 7. 配置与兼容性

- 新的 `retry` 配置放在执行策略文件（`REPORELAY_EXECUTION_POLICY_FILE`）中，与 `base_branch`、`test_command`、`model`、`sandbox` 同级；
- 缺省值建议：`max_attempts=3`、`initial_delay_seconds=10`、`max_delay_seconds=300`、`jitter_ratio=0.2`、`max_schedule_seconds=3600`；
- 现有策略文件不加 `retry` 也能启动，按缺省值启用；如果把 `max_attempts` 设为 `1`，完全关闭自动重试，行为回到当前状态（用于回滚）；
- 不新增环境变量，不改变 `REPORELAY_MAX_ATTEMPTS`（它仍用于 Router 授权和阶段一租约恢复）；
- 配置解析继续使用受限文件、当前用户所有、权限 `600` 的校验；
- 旧版本数据库无需迁移；新版本代码可以读取旧数据。

---

## 8. 测试计划

### 8.1 单元测试

| 测试 | 覆盖点 |
|---|---|
| 快照客户端 500/502/503/504 | 分类为瞬态，带退避 |
| 快照客户端 429 + `Retry-After` | 延迟取 `max(backoff, retry_after)` |
| 快照客户端 403 + `X-RateLimit-Remaining: 0` | 限流瞬态 |
| 快照客户端 403 无限流头 | 永久，不重试 |
| 快照客户端 404 / 非法重定向 / 非法 JSON / 校验失败 | 永久，不重试 |
| 模型 5xx/429/超时 | `ModelUnavailable` 可重试 |
| 模型 401/403/404 | 永久，不重试 |
| 模型输出非法补丁 | `ModelOutputInvalid` 不重试 |
| 沙箱连接失败 / 503 | 可重试（需清理） |
| 沙箱 4xx / 树摘要不匹配 | 永久 |
| 退避公式 | attempt 1/2/3、cap、jitter 边界、`Retry-After` 优先、超过 `max_schedule` |
| 策略解析 | 合法/非法 `retry` 配置 |

### 8.2 集成测试（PostgreSQL）

| 测试 | 断言 |
|---|---|
| 第一次快照瞬态失败，第二次成功 | 第一次：Ticket queued、旧 Assignment failed、新 Assignment attempt=2、`available_at` 未来、Evidence/Audit 存在；第二次：Ticket shadow_completed |
| 连续瞬态失败达到上限 | Ticket blocked / `SNAPSHOT_UNAVAILABLE_EXHAUSTED`；无无限重试；Evidence 记录每次 attempt |
| 永久错误（404） | 立即 blocked，不创建重试 Assignment |
| `Retry-After` 超过 `max_schedule_seconds` | blocked / `RETRY_DELAY_EXCEEDS_LIMIT` |
| Worker 在调度重试后崩溃 | 新 Worker 到期后领取新 Assignment；状态不丢失 |
| 心跳丢失/租约失效时失败 | 不调度重试；`recover_expired_once` 按现有逻辑处理 |
| 同一 Ticket 并发 | 始终最多一个活动 Assignment；无重复 Ticket |
| 阶段二人工重试 | 200、`run_number+1`、新 Assignment；Worker 重新授权并执行 |
| 人工重试幂等/版本冲突 | 相同 key 返回缓存；不同 payload 409；错误 version 409 |
| 阶段二重试在 model disabled 时 | 409 `REAL_EXECUTION_NOT_CONFIGURED` |
| 存量 blocked 工单 | 人工重试后可以恢复；无需迁移 |
| 10 张工单中 1 张瞬态失败 | 其余 9 张正常完成；失败工单重试后完成；无全局阻塞 |

### 8.3 端到端/回归

- 阶段一全量 e2e 不变；
- 阶段二真实执行链路（用 fake transport/sandbox）覆盖“瞬态→成功”和“瞬态→耗尽”；
- `pytest`、`ruff`、`mypy` 全绿；
- 现有全量测试全部通过；
- 用真实 GitHub 做一次人工验证：网络正常时成功；人为阻断快照主机后观察重试和耗尽行为（需要单独授权，不在本次评估内执行）。

### 8.4 安全测试

- 证据/审计/日志中不出现令牌、私钥、完整仓库文件或模型请求正文；
- 每次重试都重新授权，权限撤销后下一次 attempt 被拒绝；
- 永久安全错误不会被自动重试；
- 人工重试需要 Bearer token、幂等键和版本检查，未认证请求 401。

---

## 9. 验收标准

| 编号 | 验收项 | 通过标准 |
|---|---|---|
| G1 | 单次网络抖动自愈 | 快照第一次失败、第二次成功，无需人工操作，Ticket 最终 `shadow_completed` |
| G2 | 持续故障有界 | 达到 `max_attempts` 后 `blocked / <REASON>_EXHAUSTED`，不再自动重试 |
| G3 | 永久错误不重试 | 404/权限错误/安全校验错误立即 blocked，只有一条失败证据 |
| G4 | 退避正确 | 遵守指数退避、抖动、`Retry-After` 和 `max_schedule` |
| G5 | 持久化 | Worker 崩溃/重启后重试仍会执行 |
| G6 | 人工恢复 | 阶段二 blocked/failed 工单可通过 API 重试，幂等、版本检查、审计完整 |
| G7 | 并发安全 | 同一 Ticket 最多一个活动 Assignment，无重复 Ticket/Operation |
| G8 | 可观测 | Ticket 查询能看到 attempt 历史、失败原因、下次重试时间；审计完整 |
| G9 | 安全 | 无凭据/正文泄漏；每次重试重新授权 |
| G10 | 兼容 | 阶段一、发布器、后续事件、旧数据库全部回归通过 |
| G11 | 告警 | 重试耗尽/调度超限可被运维查询或告警发现 |
| G12 | 10 张工单场景 | 1 张瞬态失败不影响其余 9 张，失败工单可自愈或有明确人工入口 |

**生产门槛建议：** G1–G12 全部通过；P1 中的沙箱重试若未实现，必须明确接受“沙箱网络失败仍需人工重试”的风险，并在运行手册中写明。

---

## 10. 实施步骤与工作量

| 步骤 | 内容 | 预计 |
|---|---|---|
| 1 | 错误分类：`SnapshotSourceError` 属性、传输层 headers、模型/沙箱错误类型 | 0.5–1 天 |
| 2 | 执行策略 `retry` 配置与校验 | 0.25 天 |
| 3 | Worker 持久化重试调度、Evidence/Audit、租约校验 | 1–1.5 天 |
| 4 | 阶段二人工重试 API（不放网络调用） | 0.5 天 |
| 5 | 查询接口增加 Assignment 历史（可选但建议） | 0.25 天 |
| 6 | 单元/集成/e2e 测试 | 1–1.5 天 |
| 7 | 运行手册、告警查询、README/评估文档更新 | 0.5 天 |
| 8 | 回归、真实环境验证、上线检查 | 0.5–1 天 |
| **合计** | P0（GitHub/模型 + 人工重试 + 测试） | **约 2–3 天** |
| **合计** | P0 + P1（沙箱重试、租约中断重试、限流协调） | **约 4–6 天** |

**建议实施顺序：**

1. **P0-a**：快照/Issue/授权瞬态分类 + 持久化重试；
2. **P0-b**：阶段二人工重试 API + 存量工单恢复；
3. **P0-c**：测试、证据、审计、运行手册；
4. **P1-a**：模型瞬态重试（控制 token 成本）；
5. **P1-b**：沙箱瞬态重试与 task_id 幂等/清理；
6. **P1-c**：租约中断自动重试、GitHub 读限流协调、告警完善。

---

## 11. 风险与缓解

| 风险 | 后果 | 缓解 |
|---|---|---|
| 重试放大/重试风暴 | 多 Worker 同时重试打爆 GitHub/模型/沙箱 | 抖动、指数退避、`max_attempts`、`max_schedule`；P1 增加安装/仓库级读限流协调 |
| 模型重复调用成本 | 每次重试重新调用收费模型 | 只对 `ModelUnavailable` 重试；单独预算上限；P1 持久化补丁避免沙箱重试重调模型 |
| 沙箱旧任务未清理 | 重复容器、资源浪费、结果混淆 | 重试前 `cleanup(task_id)`；服务端 task_id 幂等；无法确认时 blocked |
| 误分类 | 永久错误被反复重试，或瞬态错误不重试 | 明确矩阵、单元测试覆盖 403/404/429/5xx；未知默认不重试 |
| 租约/心跳边界 | 重试调度与恢复流程竞争 | 重试事务内 `_lock_valid_lease`；失租不调度，交给 `recover_expired_once` |
| 存量 blocked 工单 | 部署后仍卡住 | 人工重试 API；运行手册给出查询和恢复步骤；不自动重放 |
| 运维误用人工重试 | 重复费用/重复执行 | 幂等键、版本检查、审计；仅在 `blocked`/`failed` 状态允许 |
| 数据库争用 | 重试调度增加写事务 | 短事务、无网络调用、只锁单行；与现有 Worker 竞争模式一致 |

**回滚：** 将执行策略 `retry.max_attempts` 设为 `1` 即可关闭自动重试；代码回滚不需要数据迁移；已调度但未执行的 retry Assignment 仍会被旧代码正常领取（旧代码只按 `queued` 领取，不关心 reason）。

---

## 12. 上线与运维

1. **部署前**：备份数据库；确认执行策略文件权限和内容；跑全量测试；
2. **部署顺序**：先部署 Worker（支持重试和新 reason code），再部署 API（开放阶段二人工重试）；两者无 schema 依赖，可独立发布；
3. **配置**：在策略文件中显式写入 `retry` 配置（不要依赖默认值），并记录到变更审计；
4. **验证**：用测试仓库制造一次瞬态失败（或使用 fake transport 集成测试），确认 Ticket 进入 `queued / TRANSIENT_RETRY_SCHEDULED`，到期后成功；
5. **存量处理**：查询 `blocked` 工单，按运行手册逐张人工重试；不要批量自动重放；
6. **监控**：观察 `TRANSIENT_RETRY_SCHEDULED`、`..._EXHAUSTED`、`RETRY_DELAY_EXCEEDS_LIMIT`、`SANDBOX_OUTCOME_UNKNOWN` 的数量；
7. **告警**：对耗尽和调度超限设置阈值；告警只读数据库/审计，不在 Worker 事务中发网络请求。

---

## 13. 待确认事项

1. **重试默认值**：是否接受 `max_attempts=3`、`initial_delay_seconds=10`、`max_delay_seconds=300`、`jitter_ratio=0.2`、`max_schedule_seconds=3600`？
2. **模型重试成本**：是否允许自动重试模型调用（按上述预算），还是 P0 只自动重试 GitHub 拉取、模型失败直接人工重试？
3. **沙箱重试**：是否接受 P1 先完成 task_id 幂等/清理再启用；在此之前沙箱网络失败只提供人工重试？
4. **租约中断**：`EXECUTION_INTERRUPTED` 是否也纳入自动重试（共用 attempt 预算），还是保持 blocked 交人工？
5. **重新贴标签**：终端状态（blocked/failed/cancelled）的 Issue 再次贴标签时，是否应创建新的工单代次？本次建议不改，避免绕过 IssueGuard 和人工重试语义；需要单独评估。
6. **存量 blocked 工单**：是否要求上线时一次性人工重试所有存量，还是只处理指定工单？
7. **告警渠道和阈值**：重试耗尽、调度超限、沙箱结果未知分别通知谁、多久内必须处理？

---

## 14. 参考资料

- [Worker 实现](../src/reporelay/worker.py)
- [GitHub 快照客户端](../src/reporelay/github_snapshot.py)
- [GitHub 只读授权](../src/reporelay/github_readonly.py)
- [模型客户端](../src/reporelay/model.py)
- [远程沙箱客户端](../src/reporelay/remote_sandbox.py)
- [工单管理 API](../src/reporelay/management.py)
- [Router](../src/reporelay/router.py)
- [数据模型](../src/reporelay/models.py)
- [状态机](../src/reporelay/domain.py)
- [执行策略](../src/reporelay/execution_policy.py)
- [阶段二验收结果](./PHASE_2_ACCEPTANCE_RESULTS.md)
- [阶段三构建报告](./PHASE_3_BUILD_REPORT_2026-11-05.md)
- [阶段三运行手册](./PHASE_3_OPERATIONS_RUNBOOK.md)
