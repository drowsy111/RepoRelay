# RepoRelay 完整项目流程

> **文档日期：**2026-11-06  
> **代码基线：**仓库当前工作区，Alembic 迁移头 `0010_pr_evidence_validity`  
> **文档性质：**以当前代码和已验收文档为准的端到端流程说明，包含业务流、技术流、状态机、数据模型、安全边界、部署运维与验收方式。  
> **相关文档：**[README](../README.md)、[项目开发文档](./PROJECT_DEVELOPMENT.md)、[阶段二验收结果](./PHASE_2_ACCEPTANCE_RESULTS.md)、[阶段三构建报告](./PHASE_3_BUILD_REPORT_2026-11-05.md)、[阶段三运行手册](./PHASE_3_OPERATIONS_RUNBOOK.md)

---

## 1. 项目定位

RepoRelay 是一个**研发工单协作智能体**：

1. 接收 GitHub Issue 的 `labeled` 事件（默认标签 `agent:fix`，阶段二起支持 `agent:refactor`）。
2. 校验 Webhook 签名、来源、触发者身份和仓库权限。
3. 为每个符合条件的 Issue 创建一个 Ticket，并持久化为可恢复的后台任务。
4. Worker 领取任务后，在受控范围内：
   - 复核当前 GitHub 状态与权限；
   - 拉取固定 commit 的仓库快照；
   - 调用模型生成结构化补丁；
   - 把快照和补丁送入云端断网容器，先跑基线测试、再跑候选测试；
   - 记录真实测试 Evidence。
5. 只有证据通过发布门槛时，才由**独立发布器**手工执行受控 GitHub 写操作，创建分支、提交和 PR。
6. 后续 PR 事件、审查、评论和检查结果会关联回原 Ticket，更新状态。
7. **不自动合并 PR**，最终由人审查决定。

项目按阶段演进，同一套代码支持两种执行配置：

| 配置 | `REPORELAY_PROFILE` | 行为 |
|---|---|---|
| 阶段一：离线模拟 | `phase1_simulation` | 假 GitHub、假权限、假模型；只产生 `planned` 动作和 `not_run` 证据，不访问真实 GitHub/模型，不执行目标仓库代码 |
| 阶段二：真实影子 | `phase2_real_shadow` | 真实 GitHub 只读授权、真实快照、真实模型、真实云端沙箱、真实测试证据；Worker 仍不写 GitHub，只生成 `create_pull_request / planned` |
| 阶段三：受控交付 | 仍为 `phase2_real_shadow` | 独立发布器 CLI 通过发布门槛后，使用独立写身份创建分支/提交/PR；事件跟进更新工单；仍不合并 |

> 说明：`docs/PROJECT_DEVELOPMENT.md` 顶部仍有“阶段三尚未开始”的历史表述；阶段三已由代码、迁移 `0008`–`0010`、发布器和真实 PR 验收完成，以 README、阶段三构建报告和本文为准。

---

## 2. 全景架构

### 2.1 组件拓扑

```text
                     GitHub
                        │  webhook（仅 issues/labeled、PR 后续事件）
                        │
              ┌─────────▼──────────┐
              │ Caddy（公网入口）   │  仅放行 POST /webhooks/github
              └─────────┬──────────┘
                        │ 转发到 Tailscale 内网
┌───────────────────────▼──────────────────────────────────────────────┐
│ 控制面（WSL 本机，Tailscale 100.97.216.36）                           │
│                                                                      │
│  ┌──────────────┐   ┌──────────────┐   ┌───────────────────────────┐  │
│  │ API (FastAPI)│   │ Router       │   │ Worker                    │  │
│  │ 验签/入库/查询│   │ 策略/GitHub  │   │ 领取/租约/模型/沙箱/证据    │  │
│  │ /cancel/retry│   │ 授权/建单     │   │ 失败分类/自动重试/告警      │  │
│  └──────┬───────┘   └──────┬───────┘   └───────────┬───────────────┘  │
│         │                  │                       │                  │
│         └──────────┬───────┴───────────┬───────────┘                  │
│                    ▼                   ▼                              │
│          ┌──────────────────┐   ┌──────────────────┐                  │
│          │ PostgreSQL 16    │   │ 发布器 Publisher  │                  │
│          │ 事件/工单/审计/证据│   │ 门槛校验/分支/PR   │                  │
│          └──────────────────┘   └────────┬─────────┘                  │
│                                          │ 独立写安装令牌             │
│          ┌──────────────────┐            │                            │
│          │ 告警接收器 8090   │            │                            │
│          └──────────────────┘            │                            │
└──────────────────────────────────────────┼────────────────────────────┘
                                           │ Tailscale + mTLS + Bearer
                                 ┌─────────▼─────────────┐
                                 │ 云服务器沙箱服务 :9443 │  systemd
                                 │ 无 GitHub/模型凭据     │
                                 │ 一次性 Docker 容器     │
                                 │ 无网络/非 root/只读根   │
                                 └───────────────────────┘

                         ┌────────────────────┐
                         │ 云端保活 timer      │ 每 30s 检查控制面 /readyz
                         │ 失败 → 本地告警接收器│ 与沙箱服务状态
                         └────────────────────┘
```

### 2.2 进程与入口

| 组件 | 入口 | 作用 |
|---|---|---|
| API | `uvicorn reporelay.api.app:app` | Webhook 接入、认证查询、取消/重试、授权重试 |
| Router | `reporelay-router` → `reporelay.router:main` | 阶段一路由；阶段二 GitHub 授权；PR 后续事件处理 |
| Worker | `reporelay-worker` → `reporelay.worker:main` | 领取 Assignment、执行模拟或真实影子流程、租约恢复 |
| Publisher | `reporelay-publisher` / `python -m reporelay.publisher` | 发布门槛、分支/提交/PR 创建、发布账本 |
| Publisher Token | `reporelay-publisher-token` / `python -m reporelay.publisher_token` | 短期写安装令牌轮换 |
| 告警 | `python -m reporelay.ops_alert_receiver` / `python -m reporelay.ops_alert` | 本地告警接收与结构化 JSONL 记录 |
| 沙箱探测 | `python -m reporelay.sandbox_probe` | 一次性容器隔离预检（独立工具，不参与主流程） |
| 云端沙箱 | `deploy/remote_sandbox/agent.py` | 无状态 mTLS 沙箱执行服务 |
| 演示 | `python -m reporelay.demo` | 阶段一合成事件闭环演示 |
| 数据库迁移 | `alembic upgrade head` | 建表/升级 schema |

---

## 3. 端到端主流程

### 3.1 流程总览

```text
GitHub labeled 事件
   │
   ▼
[API] 原始正文 HMAC 验签 → 大小/头/JSON 校验 → ingest_event
   │                                    ├─ EventInbox（投递去重）
   │                                    ├─ EventFingerprint（正文防重放）
   │                                    └─ 202 accepted / duplicate / replay，409 conflict
   ▼
[Router] 领取事件
   ├─ 阶段一：本地规则 + FakePermissionProvider → Decision → Ticket/Mandate/Assignment
   └─ 阶段二：claim（routing + 租约）→ GitHub 只读授权（事务外）→ finalize → Ticket/Mandate/Assignment
   │
   ▼
[Worker] claim_next（FOR UPDATE SKIP LOCKED + 租约）→ Ticket=running
   ├─ 阶段一：FakeModel → shadow_completed + planned/not_run
   └─ 阶段二：再次 GitHub 授权 → 固定 commit 快照 → 模型补丁 → 云端沙箱 baseline/candidate
              → Evidence + 结果状态 + create_pull_request/planned
   │
   ▼
[人工] 查询 Ticket/Evidence，决定是否发布
   │
   ▼
[Publisher CLI --execute] PublishGate → 发布前重新授权 → Operation(in_flight)
   → blob/tree/commit/ref/PR → Subscription → awaiting_review
   │
   ▼
[Router] PR 后续事件 → 按 (repository_id, pr_number) 关联 Subscription
   → 更新 head/state、evidence_valid → completed / closed_unmerged
   │
   ▼
[人工] 审查并合并/关闭；RepoRelay 不调用合并接口
```

### 3.2 步骤 0：配置加载与启动校验

核心文件：`src/reporelay/config.py`

1. `Settings.from_env()` 读取环境变量。
2. 数据库配置 `DatabaseConfig`：
   - 必须为 `postgresql+psycopg`；
   - 必须含 host/user/database/password；
   - schema 名称必须匹配 `[a-z][a-z0-9_]{0,62}`；
   - 密码可来自 `DATABASE_URL` 或 600 权限的 `DATABASE_PASSWORD_FILE`，两者只能二选一。
3. 密钥文件必须是**普通文件、权限不含组/其他位（0600 语义）**：
   - `WEBHOOK_SECRET_FILE`
   - `OPERATOR_CREDENTIAL_FILE`
   - `GITHUB_INSTALLATION_TOKEN_FILE`（阶段二，另要求属主为当前用户、绝对路径、不跟随符号链接）
   - `REPORELAY_MODEL_API_KEY_FILE`（DeepSeek）
4. 强制约束：
   - 只支持 `mode=shadow` 且 `publish_enabled=false`；
   - Webhook secret 与 operator token 必须不同且各 ≥16 字节；
   - operator token 必须是 ASCII Bearer 字符集；
   - `heartbeat_seconds < lease_seconds`；
   - `max_attempts ∈ [1,10]`。
5. 阶段一 (`phase1_simulation`)：
   - GitHub/model 后端必须显式为 `fake`；
   - 禁止任何 GitHub 凭据、执行策略、远程模型凭据。
6. 阶段二 (`phase2_real_shadow`)：
   - GitHub 后端必须为 `github_readonly`；
   - 模型后端 ∈ `disabled | lmstudio | deepseek`；
   - 必须恰好一个允许仓库、至少一个允许用户；
   - 必须提供安装 ID、owner、repo、只读令牌文件，并显式声明 `REPORELAY_GITHUB_TOKEN_READ_ONLY_ATTESTED=true`；
   - `source_id` 不能是阶段一默认的 `local-github`；
   - `lmstudio` / `deepseek` 必须提供受限执行策略文件；
   - `deepseek` 还要求 API Key 文件、`REPORELAY_MODEL_REMOTE_ATTESTED=true`，且模型 base URL 必须是 DeepSeek 官方 HTTPS 地址。

未通过校验时进程直接退出（API 启动失败 / Router/Worker `SystemExit(2)`），不会自动降级为更宽松模式。

---

### 3.3 步骤 1：Webhook 接入（API）

核心文件：`src/reporelay/api/app.py`、`src/reporelay/ingest.py`、`src/reporelay/security.py`

接口：`POST /webhooks/github`

1. **大小限制**
   - 读取 `Content-Length`，非法或为负 → `400`；
   - 超过 `REPORELAY_MAX_BODY_BYTES` → `413`；
   - 流式读取时再次累计校验，超限 → `413`。
2. **签名校验**
   - 使用**未经修改的原始请求体字节**计算 HMAC-SHA256；
   - 比较 `X-Hub-Signature-256`，格式必须为 `sha256=<64 hex>`；
   - 常量时间比较；失败 → `401`。
3. **请求头校验**
   - `X-GitHub-Delivery` 必须匹配 `[A-Za-z0-9._:-]{1,128}`；
   - `X-GitHub-Event` 必须匹配 `[a-z0-9_]{1,64}`；
   - 失败 → `400`。
4. **JSON 校验**
   - UTF-8 解码、严格 JSON（拒绝 `NaN`/`Infinity`）；
   - 顶层必须是对象；
   - 失败 → `400`。
5. **事件归一化**
   - `NormalizedEvent.from_payload()` 只保留处理所需的最小字段：仓库 ID、Issue 编号/状态、标签、触发者 ID/type/login、PR/检查/审查字段等；
   - 阶段一不保存 GitHub 身份字段；阶段二保存 installation_id 和 sender_login。
6. **入库 `ingest_event()`**（单事务）
   - `EventInbox`：对 `(execution_profile, source_id, delivery_id)` 唯一约束，冲突不插入；
   - 若同一 delivery 已存在但 `body_sha256` 不同 → 写审计 `DELIVERY_ID_COLLISION`，返回 `conflict`；
   - 若同一 delivery 且正文摘要相同 → 返回 `duplicate`；
   - `EventFingerprint`：对 `(execution_profile, source_id, body_sha256)` 唯一；即使换 delivery ID，相同正文也只路由一次；
     - 命中已存在指纹 → 新事件标记 `state=replay`，写 `ignored / REPLAY` 决策与审计，返回 `replay`；
   - 正常插入 → `state=pending`，写 `receive_event / PERSISTED` 审计，返回 `accepted`。
7. **响应**
   - `accepted` / `duplicate` / `replay`：`202`，返回 `{"status": ..., "event_id": ...}`；
   - `conflict`：`409`；
   - 数据库异常：`503`。
8. **事务语义**
   - 事件提交成功后才返回 202；
   - 不在请求线程中调用模型、GitHub API 或执行测试；
   - 相同投递并发投递由数据库唯一约束兜底。

> 注意：GitHub 的签名只覆盖请求体，不覆盖 delivery ID/event 头；GitHub 不会自动重投失败 Webhook，失败投递需人工或外部流程核对并 Redeliver。

---

### 3.4 步骤 2：Router 路由

核心文件：`src/reporelay/router.py`、`src/reporelay/policy.py`、`src/reporelay/adapters.py`

Router 主循环 `route_once()` 每轮处理：
- 阶段一：一个 `pending` 事件；
- 阶段二：一个 GitHub 授权事件（另由 `process_followup_once()` 处理 PR 后续事件）。

#### 3.4.1 本地规则 Gate（两种阶段共用）

`_local_decision()` 按顺序判断，任一命中即产生决定：

| 条件 | 结果 | reason |
|---|---|---|
| 事件类型不是 `issues` 或动作不是 `labeled` | ignored | `EVENT_NOT_TARGETED` |
| Issue 实际是 PR | ignored | `PULL_REQUEST_NOT_SUPPORTED` |
| 缺少合法仓库 ID 或 Issue 编号 | rejected | `INVALID_ISSUE` |
| 仓库不在允许列表 | rejected | `REPOSITORY_NOT_ALLOWED` |
| 触发者不是 `User`、是 ghost、或缺少 ID | rejected | `UNTRUSTED_ACTOR` |
| 触发者不在允许列表 | rejected | `ACTOR_NOT_ALLOWED` |
| 标签不是 `trigger_label`（阶段二还允许 `refactor_trigger_label`） | ignored | `LABEL_NOT_MATCHED` |
| Issue 不是 open | rejected | `ISSUE_NOT_OPEN` |
| 阶段二：installation ID 不匹配 | rejected | `INSTALLATION_NOT_ALLOWED` |
| 阶段二：登录名非法 | rejected | `ACTOR_LOGIN_INVALID` |

之后：

- **阶段一**：调用 `FakePermissionProvider.check()`：
  - `UNAVAILABLE` → `blocked / PERMISSION_UNAVAILABLE`
  - 非 `ALLOWED` → `rejected / PERMISSION_DENIED`
  - 通过 → `accepted / AUTHORIZED_SIMULATION`
- **阶段二**：调用 `GitHubReadOnlyAuthorization.authorize()`（见 3.4.3）。

#### 3.4.2 阶段一路由事务

1. `SELECT ... FOR UPDATE SKIP LOCKED` 领取最早 `pending` 事件。
2. `evaluate()` 得到 Decision。
3. `_record_decision()`（同一事务）：
   - accepted 时：
     - 确保 `IssueGuard` 存在并对该行加锁；
     - 若该 Issue 已有 Ticket 或 generation > 0 → 改为 `ignored / ISSUE_ALREADY_HANDLED`；
     - 否则 generation+1，创建 `Ticket(state=queued, mode=shadow, run_number=1)`；
     - 创建 `Mandate`（保存归一化事件 + 授权快照：仓库、触发者、标签、策略版本、权限来源、模式、simulation 标记）；
     - 创建第一个 `Assignment(state=queued, attempt=1)`；
   - 写 `DecisionRecord` 和 `AuditRecord`；
   - 事件置为 `processed`（阶段二 blocked 除外）。

#### 3.4.3 阶段二 GitHub 只读授权

**claim**（事务 1，`_claim_github_event`）：

1. 对 installation ID 取 PostgreSQL advisory transaction lock，保证同一安装的授权串行。
2. 如果同安装已有事件处于 `routing` 且租约未过期，或处于限流阻塞等待中 → 本轮暂停。
3. 选择同 source、非后续事件、`pending` 且到时间，或 `routing` 租约已过期的最早事件，`FOR UPDATE SKIP LOCKED`。
4. 若已达 `max_attempts` → 直接记录 `blocked / AUTHORIZATION_ATTEMPTS_EXHAUSTED`。
5. 否则：
   - `state=routing`；
   - `route_attempts += 1`、`route_version += 1`；
   - 写入随机 `route_token` 和 `route_expires_at`（租约）；
   - 写审计 `authorization_started`。
6. **提交事务后再执行 GitHub 网络调用**，不长时间持有数据库锁。

**GitHub 授权检查**（`GitHubReadOnlyAuthorization.authorize`，仅 GET）：

1. 本地身份快速匹配（installation/repository/user/Issue 编号/login）。
2. 读取安装令牌（600 文件，当前用户所有）。
3. `GET /installation/repositories?per_page=100`：
   - 必须恰好 1 个仓库且 ID 与事件仓库一致；
   - 若响应暴露 `admin/push/maintain/triage` 任一为 true → 拒绝 `INSTALLATION_WRITE_PERMISSIONS`；
   - total_count ≠ 1 → `INSTALLATION_SCOPE_MISMATCH`。
4. `GET /repos/{owner}/{repo}`：
   - 仓库 ID 必须匹配；
   - archived/disabled → `REPOSITORY_UNAVAILABLE`。
5. `GET /repos/{owner}/{repo}/issues/{number}`：
   - 编号匹配；
   - 不能是 PR；
   - 必须 open；
   - 当前标签中必须仍存在触发标签（fix 或 refactor）→ 否则 `LABEL_REMOVED`。
6. `GET /repos/{owner}/{repo}/collaborators/{login}/permission`：
   - 返回 user ID 必须与触发者 ID 一致；
   - 有效权限必须为 `admin` 或 `write`（GitHub 把 maintain 映射为 write）；
   - 否则 `PERMISSION_DENIED`。
7. 全部通过 → `accepted / AUTHORIZED_GITHUB`。
8. 失败分类：
   - 网络/超时、401、403/429、5xx、响应非法、响应过大 → `UNAVAILABLE` + 稳定 reason + 可选 `Retry-After`/限流等待；
   - 限流：`GITHUB_RATE_LIMITED`、`GITHUB_FORBIDDEN_OR_RATE_LIMITED`；
   - 令牌不可用 → `GITHUB_TOKEN_UNAVAILABLE`，不可重试。
9. 客户端只允许白名单 GET 路径，不跟随重定向；阶段二 Worker 的快照客户端另允许 `codeload.github.com` 的受限重定向下载。

**finalize**（事务 2，`_finalize_github_event`）：

1. 再次取安装 advisory lock。
2. 锁定事件，校验：
   - 事件仍为 `routing`；
   - `route_token` 与 claim 一致；
   - 租约未过期。
3. 若已过期 → 丢弃结果并告警日志，不写决定。
4. 若结果为 `blocked` 且可重试且未达最大次数：
   - 计算延迟 `max(min(2^(attempts-1), 30), retry_after)`；
   - 事件回到 `pending`，记录 `route_available_at`、`route_last_error`、版本号，写审计 `authorization_retry_scheduled`。
5. 否则调用 `_record_decision()`：
   - accepted → 建 Ticket/Mandate/Assignment；
   - 其他 → 记录决定；
   - 阶段二 blocked 事件保持 `blocked`，供人工 `retry-authorization`；
   - 事件写 `route_last_error`。
6. 提交前再次检查 claim 是否过期；过期则回滚，避免旧结果覆盖新结果。

**限流与重试语义**：
- 同一安装的查询串行化，并共享限流等待；
- 无明确 `Retry-After` 的 403 保守等待并标记 `GITHUB_FORBIDDEN_OR_RATE_LIMITED`；
- 自动重试上限 24 小时；可持久化等待上限 10 年；超限交人工；
- 退避指数增长、上限 30 秒，并遵守 GitHub 给出的等待时间；
- 错误、令牌失效和限流不会“默认放行”。

---

### 3.5 步骤 3：Worker 领取任务与租约

核心文件：`src/reporelay/worker.py`

#### 3.5.1 领取 `claim_next()`

1. 校验 worker ID 格式。
2. 单事务内：
   - 选择 `Assignment.state=queued`、`available_at <= now`、且 Ticket 属于当前执行配置和 source；
   - `ORDER BY created_at, id`，`FOR UPDATE SKIP LOCKED`；
   - 锁定对应 Ticket；
   - 校验 Ticket 为 `queued` 且 `run_number` 一致；
   - Ticket → `running`；`lease_sequence += 1`；
   - Assignment → `running`，写入 `lease_owner`、`lease_token`、`lease_expires_at`；
   - 写审计 `claim_assignment / LEASE_ACQUIRED`。
3. 返回 `Lease`。

并发语义：
- 不同 Worker 通过 `SKIP LOCKED` 领取不同任务；
- 同一任务同一时刻只有一个有效租约；
- 活动 Assignment 唯一索引兜底。

#### 3.5.2 心跳 `_Heartbeat`

- 每 `heartbeat_seconds`（默认 15s）调用 `renew_lease()`。
- 续约条件必须同时满足：
  - Assignment 仍 `running`；
  - owner/token 一致；
  - 租约未过期；
  - Ticket 仍 `running` 且属于当前配置。
- 续约失败或数据库异常 → 设置 `lost` 事件；Worker 丢弃本次结果，不提交。
- 真实执行中若心跳丢失，后台 watcher 会调用云端 `/cancel` 终止沙箱任务。

#### 3.5.3 过期租约恢复 `recover_expired_once()`

Worker 主循环每轮先执行：

- 找 `running` 且 `lease_expires_at <= now` 的 Assignment，`SKIP LOCKED`。
- Assignment → `expired / LEASE_EXPIRED`。
- 阶段二：
  - Ticket → `blocked`；
    - 已配置执行策略 → `EXECUTION_INTERRUPTED`
    - 未配置 → `REAL_EXECUTION_NOT_CONFIGURED`
  - 尝试调用云端 `/cleanup` 清理可能仍在运行的沙箱任务；
  - **不会自动重新排队**，交人工确认。
- 阶段一：
  - 未达最大尝试次数 → Ticket 回 `queued`，创建下一次 Assignment，延迟 `min(2^(n-1), 30)` 秒；
  - 达到上限 → Ticket `failed / LEASE_ATTEMPTS_EXHAUSTED`。
- 写审计 `recover_assignment`。

> 数据库租约只能约束本系统状态更新，无法撤销已经发出的 GitHub 请求；外部未知结果必须核对。

---

### 3.6 步骤 4：阶段一模拟执行

`process_once()` 在 `phase1_simulation` 下：

1. 领取 Lease。
2. 启动心跳。
3. 从 `Mandate.snapshot` 还原事件，再次用 `FakePermissionProvider` 执行 `evaluate()`：
   - 非 accepted → Ticket `blocked`：
     - `PERMISSION_UNAVAILABLE` → `PERMISSION_UNAVAILABLE`
     - 其他 → `CURRENT_POLICY_DENIED`
4. 通过则调用 `FakeModel.plan()` → `SimulationPlan(action=create_pull_request, action_status=planned, evidence_kind=test, evidence_status=not_run)`。
5. 结果提交：
   - 成功 `complete_lease()`：
     - Assignment `succeeded`；
     - Ticket `shadow_completed / SIMULATION_COMPLETED`；
     - Operation `create_pull_request / planned / simulation=true`；
     - Evidence `test / not_run / exit_code=null`；
   - 失败 `fail_lease()`：
     - `SimulationBlocked` → `blocked / SIMULATION_BLOCKED`
     - `SimulationFailed` → `failed / SIMULATION_FAILED`
6. 所有结果提交前都重新校验租约，旧租约结果丢弃。
7. 心跳丢失 → 丢弃结果。

阶段一的 `shadow_completed` 只代表模拟流程结束，不代表真实修复成功。

---

### 3.7 步骤 5：阶段二真实影子执行

核心函数：`_process_real_shadow()`（`src/reporelay/worker.py`）

#### 3.7.1 执行前置检查

1. 领取 Lease。
2. 如果 `model_backend=disabled` 或没有执行策略：
   - Ticket → `blocked / REAL_EXECUTION_NOT_CONFIGURED`；
   - 不执行任何真实动作。
3. 从 Mandate 读取归一化事件和授权快照。
4. 判断任务模式：
   - 标签为 `refactor_trigger_label` → 重构模式；
   - 否则 → 修复模式。

#### 3.7.2 执行前再次授权

在 Worker 内重新调用 `evaluate_github()` + `GitHubReadOnlyAuthorization`，重新检查：

- 安装/仓库/Issue 当前状态；
- 触发标签是否仍存在；
- 触发者当前权限；
- 当前策略是否仍允许。

结果映射：

| 授权结果 | Worker 行为 |
|---|---|
| accepted | 继续 |
| blocked | `PERMISSION_UNAVAILABLE`（按授权结果决定是否自动重试） |
| rejected | `CURRENT_POLICY_DENIED`（不可重试） |

这一步用于覆盖“Router 接单后权限被撤销/标签被移除”的场景。

#### 3.7.3 快照与 Issue 文本

使用 `GitHubSnapshotClient`（只读安装令牌）：

1. `resolve_base_sha(base_branch)`：
   - `GET /repos/{owner}/{repo}/branches/{branch}`；
   - 校验返回 SHA 格式。
2. `fetch_snapshot(base_sha, snapshot_limits)`：
   - `GET /repos/{owner}/{repo}/tarball/{sha}`；
   - 若 3xx：仅允许跳转到 `https://codeload.github.com`，拒绝其他主机/凭据；
   - 下载做压缩大小限制。
3. `snapshot_contents()`：
   - 校验 gzip/tar；
   - 限制压缩大小、展开大小、条目数、单文件大小、总文件大小；
   - 拒绝路径穿越、符号链接、硬链接、特殊文件、重复/冲突路径；
   - 去掉 GitHub tar 包顶层包装目录；
   - 返回 `dict[path, bytes]`。
4. `fetch_issue_text(issue_number)`：
   - 读取标题+正文，截断到 16 KiB；
   - 拒绝 PR 对象。

任何快照错误按 `SnapshotSourceError.retryable` 分类；网络/限流类错误进入自动重试。

#### 3.7.4 模型补丁

1. `_assemble_files(files, max_input_bytes)`：
   - 按路径排序；
   - 跳过非法路径、非 UTF-8、含 NUL 的文件；
   - 单文件和总输入受 `max_input_bytes` 限制；
   - 没有可用文件 → `MODEL_INPUT_EMPTY`。
2. 构建 `ChatCompletionsModel`：
   - 支持本地 LM Studio（可无认证）；
   - 支持 DeepSeek 官方端点（Bearer Key，强制关闭 thinking）；
   - `temperature=0`，`max_tokens` 由策略限制；
   - 超时、响应大小有限制。
3. 模型被要求只输出 JSON `{"path": ..., "content": ...}`，`content` 是完整文件内容：
   - 去除 markdown 代码围栏；
   - 校验 JSON、路径规范、大小、NUL；
   - 任何不合法输出 → `MODEL_OUTPUT_INVALID`，不会执行。
4. `_patch_allowed(policy, path)`：
   - 路径必须合法；
   - 必须命中 `allowed_write_paths`；
   - 不能命中 `forbidden_write_paths`；
   - 否则 `MODEL_PATCH_PATH_DENIED`。
5. 定位原文件并生成 unified diff：
   - 原文件不存在 → `MODEL_PATCH_PATH_MISSING`；
   - 原文件非 UTF-8 → `MODEL_PATCH_PATH_UNUSABLE`；
   - diff 为空 → `MODEL_PATCH_EMPTY`；
   - 计算 diff SHA-256。
6. 心跳已丢失 → 丢弃模型结果。

#### 3.7.5 云端沙箱执行

构造任务：

```json
{
  "task_id": "<ticket uuid>",
  "snapshot_b64": "<tar.gz base64>",
  "patch": {"path": "...", "content": "..."},
  "test_command": ["python", "-m", "unittest", "-v", "test_calc"],
  "limits": {
    "timeout_seconds": 120,
    "memory_mb": 256,
    "disk_mb": 128,
    "pids": 64,
    "cpus": 1.0,
    "output_bytes": 1048576
  },
  "allowed_write_paths": ["calc.py"],
  "forbidden_write_paths": ["test_calc.py", ".github/**"]
}
```

传输：

- `RemoteSandboxClient.execute()`：
  - HTTPS + 专用 CA；
  - 客户端证书 + 私钥；
  - 服务端固定客户端证书 SHA-256；
  - 独立 Bearer worker token；
  - 请求/响应大小和超时限制；
  - 网络失败或 5xx → `outcome_unknown=true`，禁止盲目重试。
- `_execute_with_cancel()`：
  - 心跳丢失时后台线程调用 `/cancel`；
  - 主线程等待 `/execute` 完成，超时为 `2 * sandbox.timeout + 60` 秒。

云端 `deploy/remote_sandbox/agent.py` 行为：

1. mTLS 握手 + token + 客户端证书指纹校验。
2. 校验 task_id、快照 base64、补丁路径/内容、测试命令、资源上限。
3. 校验补丁路径命中允许/禁止模式。
4. 建私有工作目录，挂载 tmpfs 作为磁盘配额。
5. 解包快照：
   - 限制条目数、单文件 32 MiB、总量 128 MiB；
   - 拒绝非普通文件、路径穿越、符号链接；
   - 使用 `O_NOFOLLOW|O_EXCL` 写入。
6. 工作区所有文件 chown 到 `65534:65534`。
7. 记录基线 tree digest。
8. 运行基线测试：一次性 Docker 容器
   - `--network none`
   - `--read-only`
   - `--user 65534:65534`
   - `--cap-drop ALL`
   - `--security-opt no-new-privileges`
   - `--pids-limit` / `--memory` / `--memory-swap` / `--cpus`
   - `/tmp` 受限 tmpfs
   - 工作区挂载到 `/workspace`
   - 输出读取上限；超时/取消/超输出会 kill 容器
9. 应用补丁（拒绝符号链接目标）。
10. 记录候选 tree digest，运行候选测试。
11. 返回：
    - `baseline` / `candidate`：exit_code、timed_out、cancelled、output_limited、输出摘要、输出摘要 SHA、耗时、容器 inspect；
    - `baseline_tree_digest` / `candidate_tree_digest`；
    - `baseline_files` / `candidate_files`。
12. 清理容器、卸载 tmpfs、删除工作目录。

#### 3.7.6 结果解释与证据

`_interpret_sandbox_result()` 先做安全校验：

- `cancelled=true` → `EXECUTION_CANCELLED`（Ticket `failed`）；
- baseline/candidate 必须是对象；
- 候选超时 → `SANDBOX_TIMEOUT`；
- 退出码必须为整数（基线超时除外）；
- 重新计算预期 tree digest，与沙箱返回逐一比对：
  - 基线不一致 → `BASELINE_TREE_MISMATCH`
  - 候选不一致 → `CANDIDATE_TREE_MISMATCH`
- 候选文件列表必须包含补丁路径和正确 SHA；
- 所有不一致默认 `blocked`，不发布。

结果矩阵：

**修复模式（`agent:fix`）**

| 基线结果 | 候选结果 | Ticket 状态 | reason / result | Operation |
|---|---|---|---|---|
| 超时 | 通过 | `shadow_completed` | `CANDIDATE_NEEDS_HUMAN_REVIEW` / `candidate_needs_human_review` | `create_pull_request / planned` |
| 非 0 退出 | 通过 | `shadow_completed` | `CANDIDATE_NEEDS_HUMAN_REVIEW` / `candidate_needs_human_review` | `create_pull_request / planned` |
| 0 退出（未复现） | 通过/失败 | `shadow_completed` | `NOT_REPRODUCED` / `not_reproduced` | 无 |
| 超时/非 0 | 非 0 | `failed` | `CANDIDATE_TEST_FAILED` / `candidate_test_failed` | 无 |

**重构模式（`agent:refactor`）**

| 基线结果 | 候选结果 | Ticket 状态 | reason / result | Operation |
|---|---|---|---|---|
| 通过 | 通过 | `shadow_completed` | `REFACTOR_NEEDS_HUMAN_REVIEW` / `refactor_needs_human_review` | `create_pull_request / planned` |
| 超时或失败 | — | `failed` | `REFACTOR_BASELINE_FAILED` / `refactor_baseline_failed` | 无 |
| 通过 | 失败 | `failed` | `REFACTOR_CANDIDATE_FAILED` / `refactor_candidate_failed` | 无 |

Evidence 写入：

- `baseline_reproduction`：
  - status：`passed` / `failed_as_expected` / `failed` / `timeout` / `error` / `cancelled` / `skipped`；
  - exit_code；
  - base_sha；
  - 命令 argv、cwd `/workspace`；
  - 起止时间；
  - 输出 SHA-256、输出大小；
  - 资源限制与容器 inspect；
  - tree_digest、是否超时、输出是否被截断、输出片段。
- `candidate_test`：
  - 同上 + `candidate_tree_digest`；
  - 模型名、token 用量；
  - 补丁路径、补丁 SHA-256、diff 摘要、模型原始输出摘要；
  - `candidate_patch`（发布器后续验证与写 PR 使用）。
- 失败时写 `execution_error` Evidence：原因、阶段、是否可重试、第几次尝试、下次尝试、延迟、上游状态等。

所有 JSONB 写入前会替换 NUL 字符，避免 PostgreSQL JSONB 拒绝（对应 Issue #16 修复）。

#### 3.7.7 失败分类与自动重试

`_interpret_sandbox_result()` 之外的异常映射：

| 异常来源 | reason | 是否自动重试 |
|---|---|---|
| GitHub 授权 unavailable | `PERMISSION_UNAVAILABLE` | 按授权结果的 `retryable` |
| 快照/Issue 读取瞬态 | `SNAPSHOT_UNAVAILABLE` | 按 `SnapshotSourceError.retryable`（网络/限流类） |
| 模型不可达 | `MODEL_UNAVAILABLE` | 否 |
| 模型输出非法 | `MODEL_OUTPUT_INVALID` | 否 |
| 沙箱不可用 | `SANDBOX_UNAVAILABLE` | 否（交人工） |
| 沙箱结果未知 | `SANDBOX_OUTCOME_UNKNOWN` | 否，避免重复执行 |
| 其他 OSError/ValueError 等 | `EXECUTION_ERROR` | 否 |

自动重试只针对 `_ExecutionFailure.target == blocked` 且 `retryable=True` 且策略 `retry.max_attempts > 1`：

- 未达上限：
  - 当前 Assignment `failed / RETRY_<reason>`；
  - Ticket 回 `queued / TRANSIENT_RETRY_SCHEDULED`；
  - 创建下一个 Assignment，`available_at = now + delay`；
  - 写失败 Evidence 和 `schedule_transient_retry` 审计。
- 达到上限：
  - Ticket `blocked / <reason>_EXHAUSTED`；
  - 发送 `TRANSIENT_RETRY_EXHAUSTED` 告警。
- 延迟超过单次调度上限（默认 3600s）：
  - Ticket `blocked / RETRY_DELAY_EXCEEDS_LIMIT`；
  - 发送 `TRANSIENT_RETRY_SCHEDULE_EXCEEDED` 告警。

重试参数默认：

```json
{
  "max_attempts": 3,
  "initial_delay_seconds": 10,
  "max_delay_seconds": 300,
  "jitter_ratio": 0.2,
  "max_schedule_seconds": 3600
}
```

延迟计算：指数增长 `initial * 2^(attempt-1)`，封顶 `max_delay`，加 ±20% 抖动，同时不早于 GitHub 的 `Retry-After`。

模型调用、沙箱调用、`EXECUTION_INTERRUPTED` 不自动重试，保持 blocked 交人工。

#### 3.7.8 结果提交

`_finalize_real_lease()`：

1. 重新锁定并校验租约。
2. 校验 Ticket 属于阶段二。
3. 写入 base_sha、result。
4. Assignment 状态：成功 → `succeeded`；失败 → `blocked` / `failed`。
5. Ticket 状态切换（通过状态机校验）。
6. 写入全部 Evidence。
7. 需要发布时写 `Operation(create_pull_request, planned, simulation=false)`。
8. 写审计 `complete_real_assignment` 或 `fail_real_assignment`。

---

### 3.8 步骤 6：查询与人工管理接口

核心文件：`src/reporelay/api/app.py`、`src/reporelay/management.py`、`src/reporelay/queries.py`

除 Webhook 和健康检查外，所有接口都需要操作者 Bearer token。

| 方法与路径 | 作用 |
|---|---|
| `GET /healthz` | 进程存活 |
| `GET /readyz` | 数据库可连接且 Alembic 版本等于 `0010_pr_evidence_validity` |
| `POST /webhooks/github` | Webhook 接入 |
| `GET /events?source_id=...&delivery_id=...` | 查询事件状态、决定、审计；阶段二额外返回 `route_attempts`、`route_version`、`route_available_at`、`route_last_error` |
| `GET /tickets/{id}` | 查询工单、指派历史、操作账本、证据、PR 订阅 |
| `GET /tickets/{id}/audit` | 查询工单审计 |
| `POST /tickets/{id}/cancel` | 取消 queued/running/blocked 工单 |
| `POST /tickets/{id}/retry` | 人工重试 blocked/failed 工单 |
| `POST /events/{id}/retry-authorization` | 阶段二 blocked 授权事件重新排队 |

管理接口通用规则：

- 必须提供 `Idempotency-Key`，格式 `[A-Za-z0-9._:-]{1,128}`；
- 请求体 `{"expected_version": <非负整数>}`；
- 幂等键与 payload 一起哈希：
  - 相同 key + 相同 payload → 返回**原结果**（不重复执行）；
  - 相同 key + 不同 payload → `409 IDEMPOTENCY_KEY_CONFLICT`；
- 版本不匹配 → `409 VERSION_CONFLICT`；
- 所有管理动作写审计。

取消：

- 仅允许 `queued`、`running`、`blocked`；
- 若有活动 Assignment → `cancelled / OPERATOR_CANCELLED`；
- Ticket → `cancelled`。

人工重试：

- 仅允许 `blocked` / `failed`；
- 阶段二：
  - 必须已配置模型与执行策略，否则 `409 REAL_EXECUTION_NOT_CONFIGURED`；
  - 若同一 Issue 还有其他活动 Ticket → `409 ACTIVE_TICKET`；
  - Ticket 回 `queued`，`run_number += 1`，创建新的 `Assignment(attempt=1)`；
  - Worker 在新一轮开头**重新执行完整 GitHub 授权**；
- 阶段一：
  - 重新跑当前假策略，不通过 → `403 RETRY_POLICY_DENIED`；
  - 通过 → 同样的新 run/Assignment 逻辑。

授权重试：

- 仅阶段二；
- 仅允许事件 `state=blocked`；
- 校验 `route_version == expected_version`；
- 事件回 `pending`，`route_attempts=0`，版本递增，保留未到期的限流等待时间；
- 不直接调用 GitHub。

---

### 3.9 步骤 7：受控发布（阶段三）

核心文件：`src/reporelay/publisher.py`、`src/reporelay/github_write.py`、`src/reporelay/publisher_token.py`

#### 3.9.1 触发方式

```bash
# 默认 dry-run：只做门槛检查并打印决定，不写 GitHub
uv run --no-sync --env-file .env.phase2.local python -m reporelay.publisher --ticket <UUID>

# 显式执行：轮换短期写令牌，然后创建分支/提交/PR
uv run --no-sync --env-file .env.phase2.local python -m reporelay.publisher --ticket <UUID> --execute
```

发布器要求 `REPORELAY_PROFILE=phase2_real_shadow`，并需要单独的 publisher 策略环境变量（仓库、允许/禁止路径、分支前缀、reviewer、最大补丁大小等）。

#### 3.9.2 发布门槛 `PublishGate.check()`

全部满足才允许发布：

1. Ticket 属于阶段二；
2. Ticket 状态为 `shadow_completed`；
3. `result` ∈ `candidate_needs_human_review` / `refactor_needs_human_review`；
4. 仓库 ID 与发布策略一致；
5. 尚无 PR 订阅（防重复 PR）；
6. base_sha 合法；
7. 基线 Evidence 存在：
   - 修复模式：`failed_as_expected` 且 exit_code ≠ 0，**或**基线超时且 `detail.timed_out=true`（死循环复现）；
   - 重构模式：`passed` 且 exit_code = 0；
   - 基线 base_sha 与 Ticket base_sha 一致；
8. 候选 Evidence 存在：
   - `passed` 且 exit_code = 0；
   - base_sha 一致；
9. 候选 tree digest 和基线 tree digest 均合法且**不相等**（必须产生实际改动）；
10. 候选补丁存在：
    - 路径合法；
    - 不在禁止路径，且在允许路径；
    - 非空、≤ `max_patch_bytes`、无 NUL；
    - Evidence 中的 patch_path 一致；
11. 计算分支名：
    `reporelay/fix-issue-<issue>-<ticket 前 8 hex>`（前缀可配置）；
12. 生成 PR 标题和正文（Issue、base SHA、变更路径、基线/候选退出码、候选树摘要、请求 reviewer、明确“需人工审查/不自动合并”）。

门槛不通过时：

- 写 `Operation(create_pull_request, failed)`，记录拒绝原因；
- 写审计 `publish_denied`；
- 不产生任何 GitHub 写入。

#### 3.9.3 发布前重新授权

`publish_ticket()` 在门槛通过后、进入 `publishing` 之前执行 `recheck()`：

- 从 Mandate 还原事件；
- 重新调用 GitHub 只读授权；
- 不通过 → `AUTHORIZATION_REVOKED`，写拒绝记录，不写入。

#### 3.9.4 发布账本与写操作

1. 事务内：
   - 锁定 Ticket，确认仍为 `shadow_completed`；
   - 创建 `Operation(create_pull_request, in_flight)`，记录 input_digest 和 sequence；
   - Ticket → `publishing / PUBLISH_STARTED`；
   - 写审计。
2. 写操作（`_create_pull_request`）：
   1. `find_pull_request(head, base)`：已有 PR → 直接复用；
   2. 读取 base commit，取 base tree SHA；
   3. 若目标分支已存在 → `BRANCH_CONFLICT`（不强推、不覆盖）；
   4. 创建 blob（补丁内容，base64）；
   5. 以 base tree 创建新 tree（只含一个 `100644` blob 条目）；
   6. 创建 commit（parent = base SHA），再读取 commit 校验 tree 一致；
   7. 创建 branch ref；
   8. **再次**查找 PR，仍不存在才创建 PR（尽力避免重复）；
   9. 校验 PR 响应 number 合法。
3. 写客户端边界：
   - 只允许 GET/POST；
   - 只开放：branch ref、blob、tree、commit、ref、PR 查询/创建；
   - **没有合并、强推、删除或通用写方法**；
   - 路径/分支穿越被拒绝。
4. 结果处理：

| 情况 | Operation | Ticket | 返回 |
|---|---|---|---|
| 成功 | `confirmed`，external_id=PR 号 | `awaiting_review / PR_CREATED` | `published` |
| 已有 PR | 复用并写订阅 | `awaiting_review` | `published` |
| 传输不可用（结果未知） | `unknown` | `blocked / PUBLISH_UNKNOWN` | `unknown` |
| 401/403 | `failed` | `blocked / PUBLISH_FORBIDDEN` | `failed` |
| 5xx | `unknown` | `blocked / PUBLISH_UNKNOWN` | `unknown` |
| 其他 4xx | `failed` | `blocked / PUBLISH_REJECTED` | `failed` |
| 响应不合法/冲突 | `failed` | `blocked / ...` | `failed` |
| 发布过程中 Ticket 状态被改 | `unknown` | 不覆盖 | `unknown` |

5. 成功时同一事务写：
   - `Subscription(repository_id, issue_number, pr_number, branch, base_sha, head_sha, state=open)`；
   - Operation 结果（PR 号、URL、分支、commit SHA、head SHA、候选树摘要）；
   - Ticket `result=pull_request_created`，状态 `awaiting_review`；
   - 审计 `publish_completed / PR_CREATED`。

#### 3.9.5 发布写令牌轮换

`publisher_token.ensure_publisher_token()`：

- 令牌文件与元数据文件都必须 600、当前用户所有；
- 默认到期前 300 秒刷新；未到期且元数据一致则复用（`valid`）；
- 用 App ID + 私钥生成 RS256 JWT（`openssl dgst -sha256 -sign`，私钥不出临时目录）；
- 校验安装属于该 App、仓库选择为 `selected`；
- 校验权限：
  - 必须有 `contents: write`、`pull_requests: write`、`metadata: read`；
  - 禁止 `workflows/administration/issues` 写权限；
- 签发时限定单个仓库和最小权限；
- 校验返回令牌权限、仓库范围、到期时间；
- 原子写入令牌和元数据（临时文件 + `os.replace`，600）；
- 记录 `operator-actions.log`（不记录令牌内容）。
- 发布器在每次 `--execute` 前自动调用。

---

### 3.10 步骤 8：PR 后续事件

核心文件：`src/reporelay/followup.py`

支持事件：

- `pull_request`
- `pull_request_review`
- `pull_request_review_comment`
- `check_run`
- `issue_comment`

Router 主循环调用 `process_followup_once()`：

1. 仅阶段二处理。
2. 领取同 source、`pending` 的后续事件（`SKIP LOCKED`）。
3. 归一化事件，提取 PR 号、head SHA、state、merged、review state、check 等。
4. 按 `(repository_id, pr_number)` 查 `Subscription`：
   - 不存在 → `blocked / UNKNOWN_PULL_REQUEST`，保留事件待人工核查，**不新建 Ticket**；
   - 仓库/PR 非法 → `INVALID_REPOSITORY` / `INVALID_PULL_REQUEST`。
5. 按事件类型处理：

| 事件 | 处理 |
|---|---|
| `pull_request` opened/updated | 更新订阅 state；head 变化 → `head_sha` 更新且 `evidence_valid=false`，reason `PULL_REQUEST_HEAD_CHANGED` |
| `pull_request` merged | 订阅 `state=merged`；Ticket 若 `awaiting_review` → `completed / PULL_REQUEST_MERGED`，`result=pull_request_merged` |
| `pull_request` closed 且未合并 | 订阅 `state=closed`；Ticket 若 `awaiting_review` → `closed_unmerged / PULL_REQUEST_CLOSED_UNMERGED` |
| `pull_request_review` | 只记录 `PR_REVIEW_RECORDED`，不启动新执行 |
| `pull_request_review_comment` | 只记录 `PR_REVIEW_COMMENT_RECORDED` |
| `check_run` | 只记录 `CHECK_RUN_RECORDED` |
| `issue_comment` | 只记录 `PR_COMMENT_RECORDED` |

6. 写 `DecisionRecord`（阶段二策略版本）、`AuditRecord`，事件 `processed`；阻塞类保持 `blocked`。
7. 状态不匹配（例如 Ticket 已不是 `awaiting_review`）记录 `FOLLOW_UP_STATE_MISMATCH`，不强行改状态。
8. 乱序/未知 PR 事件保留待人工，不自动创建新任务。

> 证据失效语义：`evidence_valid=false` 表示最终 PR head 没有被原候选测试覆盖；人工仍可合并，但该标记会保留在订阅中。

---

### 3.11 步骤 9：告警与运维

核心文件：`src/reporelay/ops_alert.py`、`src/reporelay/ops_alert_receiver.py`

告警链路：

```text
Worker / 运维脚本
   → emit_alert(kind, message, details)
   → /var/log/reporelay/worker-alerts.jsonl（600）
   → 可选转发 REPORELAY_ALERT_WEBHOOK_URL_FILE
   → 本地告警接收器 POST /alert（Bearer token）
   → /var/log/reporelay/alerts.jsonl
```

告警类型：

| kind | 触发条件 |
|---|---|
| `TRANSIENT_RETRY_EXHAUSTED` | 瞬态重试次数耗尽 |
| `TRANSIENT_RETRY_SCHEDULE_EXCEEDED` | 重试延迟超过单次调度上限 |
| `SANDBOX_OUTCOME_UNKNOWN` | 沙箱请求结果未知 |
| `GATEWAY_HEALTH_FAILED` | 云端保活检测到控制面 `/readyz` 失败 |

特点：

- 告警在数据库事务提交后发送；发送失败不回滚工单；
- 告警日志是事实来源；
- Webhook URL/token 文件必须 600；
- 默认只写本地 JSONL，第三方分页需显式配置。

云端保活（按运行手册，代码不在本仓库）：

- `reporelay-keepalive.timer` 每 30 秒检查控制面 `/readyz` 与云端沙箱服务；
- 失败写 journal 并调用本地告警接收器。

---

## 4. 状态机

### 4.1 Ticket 状态

定义：`src/reporelay/domain.py`

```text
queued ──────────────► running ──────────────► shadow_completed ──► publishing ──► awaiting_review ──► completed
  │                       │                                                          │
  │                       ├──► blocked ──► queued（人工重试）                         └──► closed_unmerged
  │                       ├──► failed  ──► queued（人工重试）
  │                       └──► cancelled
  ├──► cancelled
  blocked ──► queued / cancelled
  failed  ──► queued
  publishing ──► awaiting_review / blocked / failed / cancelled
```

允许的转换：

| 当前 | 可转换到 |
|---|---|
| `queued` | `running`, `cancelled` |
| `running` | `queued`, `blocked`, `failed`, `cancelled`, `shadow_completed` |
| `blocked` | `queued`, `cancelled` |
| `failed` | `queued` |
| `cancelled` | 无 |
| `shadow_completed` | `publishing` |
| `publishing` | `awaiting_review`, `blocked`, `failed`, `cancelled` |
| `awaiting_review` | `completed`, `closed_unmerged` |
| `completed` | 无 |
| `closed_unmerged` | 无 |

所有状态变更通过 `transition_ticket()`：校验转换合法、写入 reason、`version += 1`。

### 4.2 Assignment 状态

```text
queued → running → succeeded
              ├──► blocked
              ├──► failed
              ├──► expired（租约过期回收）
              └──► cancelled（人工取消）
```

约束：

- 同一 Ticket 同一时刻最多一个 `queued`/`running` Assignment（部分唯一索引）；
- `running` 必须有 owner、token > 0、到期时间；
- `(ticket_id, run_number, attempt_number)` 唯一。

### 4.3 Event 状态

```text
pending → routing → processed
   ▲          │
   │          ├──► blocked（阶段二授权失败/耗尽，可人工重试）
   │          └──► pending（可重试的授权失败，延迟后再试）
   └── 人工 retry-authorization

pending → replay（同正文重复）
pending → processed（阶段一或后续事件）
```

### 4.4 Operation 状态

```text
planned → prepared → in_flight → confirmed
                         ├──► unknown（结果未知，交人工核对）
                         └──► failed
```

阶段一/阶段二 Worker 只写 `planned`；发布器写 `in_flight` 及后续状态。

---

## 5. 数据模型与事务边界

### 5.1 表结构（13 张）

| 表 | 作用 | 关键约束 |
|---|---|---|
| `event_inbox` | Webhook 投递收件箱 | `(execution_profile, source_id, delivery_id)` 唯一；状态/租约/重试字段 |
| `event_fingerprint` | 已验签正文防重放 | `(execution_profile, source_id, body_sha256)` 唯一 |
| `issue_guard` | 同一 Issue 接单代次保护 | `(execution_profile, repository_id, issue_number)` 主键；generation |
| `ticket` | 工作任务 | 同一 Issue 同代次唯一；活动 Ticket 部分唯一索引；状态/版本/运行轮次 |
| `mandate` | 授权快照 | 每个 Ticket 一条；保存归一化事件 + 授权字段；mode 必须 shadow |
| `assignment` | 一次执行尝试 | `(ticket_id, run_number, attempt_number)` 唯一；活动 Assignment 部分唯一索引；租约字段 |
| `decision` | 路由/策略决定 | 每个事件最多一条；outcome/reason/permission_source |
| `operation` | 外部动作账本 | 非模拟动作 `(ticket_id, kind, sequence)` 唯一；状态机；外部 ID/结果摘要 |
| `subscription` | Ticket 与 PR 关联 | `(repository_id, pr_number)` 唯一；head SHA、state、evidence_valid |
| `evidence` | 测试/执行证据 | status 与 exit_code 约束；候选树摘要、补丁、日志摘要、资源使用 |
| `audit` | 关键动作审计 | 事件/工单、action、actor、reason_code |
| `management_request` | 取消/重试幂等 | `(operator_id, ticket_id, action, key_hash)` 唯一；payload 哈希 |
| `event_management_request` | 授权重试幂等 | `(event_id, operator_id, key_hash)` 唯一；payload 哈希 |

### 5.2 事务边界

1. **Webhook 入库**：`event_inbox` + `event_fingerprint` + 审计/重放决定在同一事务提交。
2. **Router 阶段一**：锁定事件、IssueGuard、Ticket 创建、Mandate、Assignment、Decision、Audit 在同一事务。
3. **Router 阶段二**：
   - claim 事务：只更新事件租约/尝试次数；
   - GitHub 网络调用在事务外；
   - finalize 事务：校验 token/租约后写决定和工单；
   - 外部调用不长时间占用数据库锁。
4. **Worker 领取**：Assignment 和 Ticket 同事务锁定更新。
5. **Worker 结果提交**：校验租约后，Assignment/Ticket/Evidence/Operation/Audit 同事务。
6. **发布器**：
   - 门槛检查只读；
   - recheck 在事务外；
   - 进入 publishing + 创建 in_flight Operation 在事务内；
   - GitHub 写操作在事务外；
   - 成功/失败结果再单独事务落库。
7. **后续事件**：订阅更新、Ticket 状态、Decision、Audit 同事务。

### 5.3 迁移历史

| 版本 | 内容 |
|---|---|
| `0001_phase1_phase_one_schema` | 阶段一基础表 |
| `0002_assignment_guard_guard_active_assignments` | Assignment/IssueGuard 约束 |
| `0003_retry_backoff_schedule_safe_recovery_retries` | 重试退避与恢复 |
| `0004_permission_source_record_simulated_permission_source` | permission_source |
| `0005_phase2_routing` | 阶段二路由/隔离字段 |
| `0006_real_shadow_evidence` | 真实影子证据字段 |
| `0007_evidence_status_width` | `evidence.status` 扩到 32 |
| `0008_phase3_delivery` | operation 账本字段、candidate_patch、subscription |
| `0009_phase3_ticket_states` | 交付状态与活动任务索引 |
| `0010_pr_evidence_validity` | `subscription.evidence_valid` |

`/readyz` 只有在数据库版本严格等于 `0010_pr_evidence_validity` 时才返回 ready。

---

## 6. 安全与隔离边界

### 6.1 输入与授权

- Webhook：原始正文 HMAC-SHA256 + 恒定时间比较；请求体大小、头格式、JSON 严格校验。
- 触发者：必须是允许的真实用户；bot/ghost/未知类型拒绝；阶段二再用 GitHub 当前权限复核。
- 仓库/安装：稳定 ID 匹配，不依赖可变名称。
- 标签：事件标签与当前 Issue 标签都校验；执行前再次复核。
- 事件防重：
  - delivery ID 唯一；
  - 正文指纹唯一（换 delivery 也防重放）；
  - 同一 Issue 仅一个活动 Ticket；
  - 人工重试才产生新 run。
- 执行前复核：Worker 和 Publisher 都会重新执行 GitHub 授权；授权失效/标签移除会阻塞，不使用旧授权。

### 6.2 不信任输入

- Issue 标题/正文、评论、仓库文件、模型输出、测试日志、补丁都视为不可信数据。
- 模型不能修改系统策略、不能扩大工具权限。
- 模型输出路径必须通过允许/禁止路径检查。
- 快照路径穿越、绝对路径、符号链接、特殊文件全部拒绝。
- 沙箱中运行的测试代码不能访问网络、宿主目录、Docker socket 或凭据。

### 6.3 凭据分离

| 凭据 | 持有者 | 权限 |
|---|---|---|
| Webhook secret | API/Router | 仅验签 |
| Operator Bearer token | 管理 API | 查询/取消/重试 |
| GitHub 只读安装令牌 | Router/Worker/Publisher recheck | 单仓库 Metadata/Issues/Contents/Pull requests/Checks read |
| GitHub 写安装令牌 | Publisher | 单仓库 Contents write、Pull requests write、Metadata read |
| 模型 API Key | Worker（DeepSeek） | 仅模型调用 |
| 沙箱 worker token + 客户端证书 | Worker | 仅调用云沙箱 |
| 云沙箱服务端证书/私钥 | 云服务器 | mTLS |

关键约束：

- 沙箱**不持有** GitHub/模型凭据；
- 发布写身份与只读身份分离；
- 写令牌只用于本地发布器；
- 所有敏感文件必须绝对路径、普通文件、600、当前用户所有；
- 不允许将 secret 写入样例、命令行、日志或聊天。

### 6.4 影子模式保证

- Ticket/Mandate 的 `mode` 检查约束为 `shadow`；
- 阶段二 Worker 只写 `create_pull_request / planned / simulation=false`，不发送 GitHub 写请求；
- 发布器必须显式 `--execute` 才写入，默认 dry-run；
- 发布器写客户端没有合并接口；
- 云端沙箱与 Worker 均无写令牌；
- 阶段一的 FakeGitHub.write() 直接抛异常。

### 6.5 网络与沙箱

- 公网入口：Caddy 仅放行 `POST /webhooks/github`，限制请求体和超时；其他路径 404。
- 控制面默认只绑定必要的 Tailscale/本机地址。
- 云端沙箱：
  - 独立云主机，云主机提供 VM 边界；
  - 容器与云主机共享内核，不能宣称可抵御所有逃逸；
  - 无网络、非 root、只读根、cap-drop、no-new-privileges、资源限制、受限 tmpfs；
  - 路径/符号链接防护；
  - 结束后清理容器、挂载和工作目录。
- 沙箱不可用时任务阻塞，**不会回退到宿主机执行**。

### 6.6 数据外发

- `lmstudio`：本地/内网端点，仓库内容不出本地边界。
- `deepseek`：会把 Issue 正文和按策略选中的仓库文件发送到 `https://api.deepseek.com`。
  - 必须显式设置 `REPORELAY_MODEL_REMOTE_ATTESTED=true`；
  - 必须提供受限 API Key 文件；
  - 模型端点/路径固定为 DeepSeek 官方地址；
  - 每次执行只调用一次模型，输入 ≤64 KiB，输出 ≤4096 tokens；
  - 跨任务费用预算仍未实现。

---

## 7. 部署与运行流程

### 7.1 环境要求

- Python 3.12.3
- `uv` 0.12.13（`pyproject.toml` 固定）
- PostgreSQL 16（阶段一测试库、阶段二独立库）
- 阶段二真实执行额外需要：
  - 专用 GitHub App / 安装 / 只读令牌
  - 模型后端（LM Studio 或 DeepSeek）
  - 云端沙箱服务（Ubuntu 22.04 + Docker + systemd）
  - Tailscale、专用 CA、双向 TLS 证书

### 7.2 本地数据库

阶段一测试库：

```bash
docker compose --env-file .env -f deploy/compose.yaml up -d
```

阶段二独立库：

```bash
docker compose --env-file .env.phase2.local -f deploy/phase2.compose.yaml up -d
```

- 阶段一：`127.0.0.1:55432`，数据库 `reporelay_phase1_test`，schema `reporelay_phase1_app`
- 阶段二：`127.0.0.1:55433`，数据库 `reporelay_phase2`，schema `reporelay_phase2`
- `pull_policy: never`：不会自动拉取镜像，需本地已有固定摘要镜像
- Compose 只初始化管理员；应用角色和 schema 需由管理员单独创建
- 不得未经备份删除数据卷

### 7.3 安装与迁移

```bash
uv sync --locked --group dev --default-index https://pypi.org/simple
uv run --no-sync --env-file .env.phase1.local alembic upgrade head
```

- 迁移必须由单个进程执行，避免并发抢跑；
- 升级前备份并确认目标 schema；
- 迁移 `0005_phase2_routing` 不会自动应用到现有应用库；
- 旧版程序与迁移后的 schema 不可混用；
- 有真实/模拟记录时降级会被拒绝。

### 7.4 启动顺序

| 顺序 | 服务 | 命令 |
|---|---|---|
| 1 | 数据库 | `docker compose ... up -d` |
| 2 | 迁移 | `alembic upgrade head` |
| 3 | API | `uvicorn reporelay.api.app:app --host <地址> --port 8000` |
| 4 | Router | `reporelay-router` |
| 5 | Worker | `reporelay-worker` |
| 6 | 告警接收器 | `python -m reporelay.ops_alert_receiver` |
| 7 | 云端沙箱 | `systemctl start reporelay-sandbox` |
| 8 | 云端保活 | `systemctl start reporelay-keepalive.timer` |

阶段一二三使用同一套启动方式，差异在 `--env-file` 和配置内容。

### 7.5 阶段一本地演示

1. 启动 API、Router、Worker。
2. 运行：

```bash
uv run --no-sync --env-file .env.phase1.local python -m reporelay.demo
```

3. 演示会：
   - 生成合成 `issues/labeled` 事件；
   - 用配置中的合成允许列表 ID；
   - 正确计算 HMAC；
   - 等待 Router 产生 accepted 决定；
   - 轮询 Ticket 直到 `shadow_completed`；
   - 超时或失败明确报错，不伪报成功。

### 7.6 发布操作

```bash
# dry-run 查看门槛决定
uv run --no-sync --env-file .env.phase2.local python -m reporelay.publisher --ticket <UUID>

# 实际创建分支/提交/PR（自动轮换写令牌）
uv run --no-sync --env-file .env.phase2.local python -m reporelay.publisher --ticket <UUID> --execute
```

- 发布前确认 Issue、证据和人工审查计划；
- 发布器不会合并 PR；
- 失败/未知结果会阻塞 Ticket，按运行手册核查后再处理。

### 7.7 备份与恢复

```bash
docker exec -u postgres reporelay-phase2-db-postgres-1 \
  pg_dump -U reporelay_phase2_admin -d reporelay_phase2 \
  -n reporelay_phase2 --no-owner --no-privileges \
  > secrets/backups/<timestamp>/reporelay_phase2.sql
chmod 600 secrets/backups/<timestamp>/reporelay_phase2.sql
```

- 恢复演练必须在临时数据库进行；
- 完成后删除临时库；
- 不覆盖生产 schema，不删除数据卷；
- 保留策略：事件/日志建议 7 天，审计建议 30 天；当前只报告不删除；
- Webhook secret 仍被接受期间，不得删除 `event_fingerprint` / `issue_guard` 防重记录。

---

## 8. 失败与恢复矩阵

| 场景 | 系统行为 | 恢复方式 |
|---|---|---|
| Webhook 签名错误 | 401，不入库 | 检查 secret/来源 |
| 请求体超限 | 413 | 检查发送方 |
| 同 delivery 不同正文 | 409 + 审计 | 人工核查 |
| 同正文换 delivery | 202 replay，不重复路由 | 无需处理 |
| 数据库不可用 | 503，事件不确认 | 修复数据库后重投 |
| Router 在 GitHub 授权中崩溃 | 事件保持 routing，租约过期后可重新 claim | 自动恢复 |
| GitHub 授权失败/限流 | 事件 pending/blocked + 退避；不默认放行 | 等限流结束或人工 retry-authorization |
| 授权尝试耗尽 | blocked `AUTHORIZATION_ATTEMPTS_EXHAUSTED` | 人工核对后重试 |
| Worker 崩溃/失租 | Assignment expired；阶段二 Ticket blocked `EXECUTION_INTERRUPTED`，清理沙箱 | 人工确认后 `/tickets/{id}/retry` |
| 阶段一失租 | 自动有限重试；耗尽 failed | 人工 retry |
| 模型不可达/输出非法 | blocked，不自动重试 | 修复模型后人工 retry |
| 沙箱不可用/结果未知 | blocked，不自动重试 | 先确认旧容器清理，再人工 retry |
| 快照/GitHub 读取瞬态错误 | 按策略自动重试（默认 3 次） | 耗尽后人工 retry |
| 测试未复现 | shadow_completed `NOT_REPRODUCED` | 不发布，人工判断 |
| 候选测试失败 | failed `CANDIDATE_TEST_FAILED` | 人工判断是否重试 |
| 基线/候选树摘要不一致 | blocked | 人工核查，不发布 |
| 发布门槛不通过 | 写 denied 操作与审计 | 修正证据/补齐条件 |
| 发布前权限撤销 | 拒绝发布 | 重新授权 |
| 发布结果未知 | Operation unknown，Ticket blocked | 先查询 GitHub 实际状态，禁止盲目重试 |
| PR head 变化 | `evidence_valid=false` | 人工审查或重新测试 |
| 未知 PR 的后续事件 | blocked，保留待核查 | 人工关联/忽略 |
| PR 合并 | completed | 无自动部署 |
| PR 未合并关闭 | closed_unmerged | 无自动重启 |

---

## 9. 测试与验收流程

### 9.1 测试分层

| 层 | 目录 | 内容 |
|---|---|---|
| 单元 | `tests/unit/` | 签名、策略、状态机、模型客户端、快照校验、GitHub 客户端、执行策略、发布门槛、令牌、TLS、告警等 |
| 集成 | `tests/integration/` | 使用专用 PostgreSQL：事件接入/路由、Worker 租约/管理、迁移、阶段二只读、重试、发布器、后续事件 |
| 端到端 | `tests/e2e/` | 阶段一完整事件流、真实本机 API/Router/Worker 进程 |

### 9.2 运行命令

```bash
uv lock --check --default-index https://pypi.org/simple
uv run --no-sync ruff format --check .
uv run --no-sync ruff check .
uv run --no-sync mypy src
uv run --no-sync --env-file .env.phase1.test pytest -q
```

- 单元测试可单独运行：`uv run --no-sync pytest -q tests/unit`
- 完整测试要求：
  - `REPORELAY_TEST_DATABASE_ACK=isolated`
  - 专用非管理员 PostgreSQL 16
  - 测试角色可在专用测试库建 schema
- 缺少条件时测试失败，不会用跳过冒充通过。
- 每个测试在自建且拥有的随机 schema 中迁移，并以 `RESTRICT` 清理自己的对象。
- 测试不会删除数据库、共享 schema、容器或数据卷。

### 9.3 已记录的验收结果

| 时间/文档 | 结果 |
|---|---|
| 2026-11-02 阶段一 | 57 项通过（22 单元、32 集成、3 e2e），T1–T13 |
| 2026-11-05 阶段二 | 213 项通过；真实 GitHub 投递、只读授权、快照、LM Studio、云端沙箱、真实证据跑通 |
| 2026-11-05 阶段三 | 277 项通过；真实 PR #9/#13/#15，发布器、后续事件、令牌轮换、告警、备份恢复 |
| 2026-11-05 DeepSeek 后端切换 | 多 Agent 评估文档记录 288 项通过（尚未用真实 Key 推理） |

> 测试数量来自相应文档记录；实际运行以当前工作区命令输出为准。

### 9.4 阶段验收要点

- 阶段一：重复投递、进程中断、非法状态变化、零 GitHub 写、离线可运行。
- 阶段二：真实投递 202、错误签名 401、并发去重、权限撤销、失租恢复、沙箱隔离、真实证据、镜像逃逸/路径/资源限制。
- 阶段三：发布门槛、禁止路径、幂等与已有 PR 复用、未知结果阻塞、发布前撤销、PR 后续事件、head 变更证据失效、人工审查、不自动合并。

---

## 10. 当前限制与后续方向

### 10.1 已知限制

1. **单仓库/单语言范围**：阶段二只允许一个仓库；演示目标为 Python `calc.py` 与固定测试命令。
2. **不自动合并**：PR 必须人工审查；RepoRelay 无合并接口。
3. **OS 级零写审计未完成**：当前为零写证据是令牌级/客户端级；统一出口的操作系统级审计仍是加固项。
4. **沙箱隔离边界**：容器与云主机共享内核；不能宣称抵御所有逃逸；沙箱不可用时阻塞，不回退宿主机。
5. **模型费用预算**：未实现跨任务费用上限和价格告警；DeepSeek 接入必须显式确认数据外发。
6. **PR 补投**：GitHub 不会自动重投失败 Webhook；需人工或外部流程 Redeliver。
7. **只读令牌人工轮换**：阶段二只读令牌短期有效，过期后需重新签发；Worker 每次读取文件。
8. **后续事件只记录**：审查/评论/检查事件不会自动启动新一轮代码修改。
9. **证据边界**：测试通过不等于需求正确解决；人工审查仍是最终门槛。
10. **文档历史表述**：部分早期文档仍保留阶段推进前的状态文字，以当前代码和最新验收文档为准。

### 10.2 后续候选（已在文档中评估，未实现）

- **多 Agent 改造（L2 有界自治）**：`docs/多agent改造方案.md` 评估了 Planner/Coder/Verifier 串行与 Coordinator + Execution Session 方案；当前代码仍是单 Agent 固定流水线。
- **飞书通知**：`docs/FEISHU_NOTIFICATION_ASSESSMENT_2026-11-06.md` 建议由本地告警接收器单向转发飞书自定义机器人；尚未实施。
- **第三方分页告警**：可通过 `REPORELAY_ALERT_WEBHOOK_URL_FILE` 配置 HTTPS webhook。
- **head 变化后重新测试**：当前 `evidence_valid=false` 如实保留；可补充“重新测试再合并”的样本。

---

## 11. 快速命令清单

```bash
# 安装
uv sync --locked --group dev --default-index https://pypi.org/simple

# 迁移
uv run --no-sync --env-file .env.phase1.local alembic upgrade head

# 启动阶段一
uv run --no-sync --env-file .env.phase1.local uvicorn reporelay.api.app:app --host 127.0.0.1 --port 8000
uv run --no-sync --env-file .env.phase1.local reporelay-router
uv run --no-sync --env-file .env.phase1.local reporelay-worker

# 阶段一演示
uv run --no-sync --env-file .env.phase1.local python -m reporelay.demo

# 发布 dry-run / 执行
uv run --no-sync --env-file .env.phase2.local python -m reporelay.publisher --ticket <UUID>
uv run --no-sync --env-file .env.phase2.local python -m reporelay.publisher --ticket <UUID> --execute

# 写令牌轮换
uv run --no-sync --env-file .env.phase2.local python -m reporelay.publisher_token
uv run --no-sync --env-file .env.phase2.local python -m reporelay.publisher_token --force

# 告警接收器
uv run --no-sync python -m reporelay.ops_alert_receiver --host <tailscale-ip> --port 8090

# 沙箱预检（独立工具，不参与主流程）
uv run --no-sync python -m reporelay.sandbox_probe --image '<sha256:...>'

# 测试与静态检查
uv lock --check --default-index https://pypi.org/simple
uv run --no-sync ruff format --check .
uv run --no-sync ruff check .
uv run --no-sync mypy src
uv run --no-sync --env-file .env.phase1.test pytest -q
```

---

## 12. 模块地图

```text
src/reporelay/
├── api/app.py              # FastAPI 应用、Webhook、查询与管理接口
├── ingest.py               # 验签后的入库、投递去重、正文指纹
├── security.py             # HMAC 验签、操作者 Bearer 校验
├── config.py               # 环境配置、密钥文件校验、模式约束
├── db.py                   # Engine、schema 搜索路径、迁移版本检查
├── domain.py               # Ticket 状态机、NormalizedEvent、Decision
├── models.py               # SQLAlchemy 模型（13 张表）
├── state.py                # 统一 Ticket 状态转换
├── policy.py               # 本地规则 Gate、阶段一/阶段二决定
├── adapters.py             # 假权限、假模型、协议定义
├── router.py               # 事件路由、GitHub 授权 claim/finalize、主循环
├── github_readonly.py      # 只读 GitHub 授权客户端
├── github_snapshot.py      # 固定 commit 快照 + Issue 文本读取
├── snapshot.py             # 快照校验、内容提取、临时目录导入
├── model.py                # OpenAI 兼容 Chat Completions 客户端
├── remote_sandbox.py       # 云端沙箱 mTLS 客户端
├── execution_policy.py     # 执行策略文件加载与重试计算
├── worker.py               # 领取/租约/心跳/模拟/真实影子/失败重试
├── management.py           # 取消、重试、授权重试、幂等
├── queries.py              # 事件/工单/审计查询序列化
├── followup.py             # PR 后续事件关联与状态更新
├── publisher.py            # 发布门槛、发布器 CLI、发布账本
├── github_write.py         # 受限 GitHub 写客户端
├── publisher_token.py      # 发布写令牌轮换
├── ops_alert.py            # 结构化告警
├── ops_alert_receiver.py   # 本地告警接收器
├── sandbox_probe.py        # 一次性容器隔离预检（独立工具）
├── demo.py                 # 阶段一合成演示
└── worker_tls.py           # 未来远程 Worker 的 mTLS 构件
```

```text
deploy/
├── compose.yaml            # 阶段一测试 PostgreSQL 16
├── phase2.compose.yaml     # 阶段二独立 PostgreSQL 16
├── remote_sandbox/agent.py # 云端无状态 mTLS 沙箱服务
└── retention_report.sql    # 数据保留报告（只报告不删除）

migrations/versions/        # 0001–0010 Alembic 迁移
config/                     # 运行/测试/阶段二配置模板
tests/                      # unit / integration / e2e
docs/                       # 阶段评估、验收、构建、修复与运维文档
```

---

## 13. 一句话总结

RepoRelay 的完整流程是：

**GitHub 标签事件 → 验签入库与防重 → 规则与 GitHub 权限授权 → 创建工单与租约任务 → Worker 快照/模型/断网沙箱验证 → 真实证据落库 → 人工触发受控发布器创建 PR → 后续 PR 事件回写工单 → 人工审查合并**。

全程坚持三个边界：**模型只产出建议、沙箱只执行受限代码、GitHub 写入只由独立发布器在证据门槛和人工触发后执行**。
