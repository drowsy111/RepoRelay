# RepoRelay：影子任务闭环

阶段一实现模拟 Issue 事件的验签、持久化、策略判断、任务分派、Worker 租约恢复及认证查询。**阶段一模拟配置**不会访问真实 GitHub 或模型、执行目标仓库代码、修改仓库或创建 PR。`shadow_completed` 只表示模拟流程结束；计划动作标记为 `planned`，未运行的目标测试标记为 `not_run`。

```text
模拟 Webhook → PostgreSQL 事件收件箱 → Router / 假权限
             → Ticket + Assignment → 模拟 Worker → 认证查询与审计
```

## 阶段二进展（已验收）

> **2026-11-05 更新：**真实 GitHub 投递、只读授权、云端断网沙箱、模型后端和真实测试证据已跑通；验收矩阵在用户确认的口径下通过。剩余 OS 出口审计、外部分页和收费模型预算等加固项见[阶段二验收结果](docs/PHASE_2_ACCEPTANCE_RESULTS.md)。

已按[构建前评估](docs/PHASE_2_PRE_BUILD_ASSESSMENT.md)开始建设**只读授权与隔离路由基础**，采用用户确认的严格方案 A：RepoRelay 不向 GitHub 发送 POST；令牌签发和失败投递补投由系统外人工处理。触发者必须在用户允许名单中，且当前仓库基础权限为 `write` 或 `admin`；GitHub 将 `maintain` 映射为 `write`。这不代表给 App 写权限。

目前实现的范围：

- `phase2_real_shadow` 显式区分阶段一，事件、去重、Issue 防重、任务和 Worker 按执行阶段隔离；原历史授权快照与 `not_run` 证据保留。
- 使用安装令牌从固定的 `api.github.com` 读取安装可访问的单一仓库、仓库状态、Issue 当前状态/标签及触发者当前权限；客户端只发 GET，不跟随重定向。触发者是贴标签的人，核验登录名对应的用户 ID，而非 Issue 作者。
- GitHub 查询不持有数据库锁；事件领取有期限和防过期提交保护。错误、令牌失效和限流不会放行；退避、最多尝试次数和人工重试状态保存在数据库，同一数据库 schema 内同一安装的查询会串行并共享限流等待。
- 配置 `REPORELAY_MODEL_BACKEND=disabled` 时 Worker 继续以 `REAL_EXECUTION_NOT_CONFIGURED` 阻塞；配置真实执行策略后，Worker 执行 GitHub 只读复核、固定提交快照、模型结构化补丁、云端断网沙箱测试和真实证据落库。影子模式仍只生成 `planned` 动作，不写 GitHub。
- GitHub 授权与快照/Issue 读取的瞬态网络错误按执行策略 `retry` 持久化重试（默认 3 次，指数退避，抖动 20%，单次调度上限 3600 秒）；重试耗尽、调度超限和 `SANDBOX_OUTCOME_UNKNOWN` 会发送运维告警。模型和沙箱不自动重试；阶段二 `blocked` / `failed` 工单可通过 `POST /tickets/{id}/retry` 人工恢复，复用同一 Ticket 并递增 `run_number`。运维步骤见[阶段三运行手册](docs/PHASE_3_OPERATIONS_RUNBOOK.md)。
- 阶段二支持 `agent:refactor` 标签：重构任务要求沙箱基线测试和候选测试都通过，树摘要校验通过，且补丁非空；成功时生成 `shadow_completed / REFACTOR_NEEDS_HUMAN_REVIEW`，记录 `create_pull_request` planned 操作，交由发布器人工审阅。`agent:refactor` 仅阶段二生效，标签名可通过 `REPORELAY_REFACTOR_TRIGGER_LABEL` 配置。
- 真实执行仍缺部分验收项：真实入口并发去重、非允许用户/bot、权限撤销、Worker 失租/重启、恶意快照、完整零写出口审计和运维告警。不得据此宣称阶段二完整通过。

阶段二配置模板为 [`config/phase2.runtime.env.example`](config/phase2.runtime.env.example)，默认不能启动。用户已提供授权的演示仓库及 GitHub App、安装和用户 ID，独立数据库也已准备；真实 HTTPS 入口、模型后端和云端沙箱已配置。2026-11-05 的安装令牌已过期，后续真实事件需重新签发并重新验证只读范围；剩余验收项见结果文档。

**部署方向（已实现）：**RepoRelay 控制面保留在本地，沙箱位于专用于本项目的云服务器；通过 Tailscale 连接，云端无状态沙箱服务在容器外接收受限任务并注入断网沙箱。容器不持有 GitHub 令牌、私钥或模型凭据。模型默认可使用本地/内网 LM Studio，也可显式切换为 DeepSeek API；后者会把 Issue 正文和按策略选中的仓库文件发送到第三方服务，必须由操作者显式确认数据边界。容器仍与云服务器共享内核；Tailscale 不替代应用认证，断网也不能证明容器无法逃逸。公网 HTTPS 已通过 Caddy 限制为仅 `POST /webhooks/github`，域名、证书和 DNS 仍需持续运维。详见[阶段二验收结果](docs/PHASE_2_ACCEPTANCE_RESULTS.md)。

### 模型后端

`REPORELAY_MODEL_BACKEND` 支持 `disabled`、`lmstudio`、`deepseek`：

- `lmstudio`：OpenAI 兼容的本地或内网端点，不把仓库内容发送给第三方。
- `deepseek`：调用 `https://api.deepseek.com/v1/chat/completions`，模型 `deepseek-flash`；请求会关闭 thinking，以获得稳定的结构化 JSON 补丁。
- `disabled`：Worker 保持阻塞，不执行真实模型。

使用 `deepseek` 时必须同时设置受限的 API Key 文件和显式远程模型声明；代码会把端点和路径固定到 DeepSeek 官方地址，拒绝其他主机、HTTP、凭据或查询参数。API Key 文件必须是当前用户所有、权限 `600` 的普通文件；不要把 Key 写进命令行、日志、样例或聊天记录。

```bash
install -m 600 /dev/null /root/.config/reporrelay/creds/deepseek-api-key
# 用编辑器将 sk-... 写入上述文件，然后设置：
# REPORELAY_MODEL_BACKEND=deepseek
# REPORELAY_MODEL_API_KEY_FILE=/root/.config/reporrelay/creds/deepseek-api-key
# REPORELAY_MODEL_REMOTE_ATTESTED=true
```

当前每次真实执行只调用模型一次：输入受执行策略的 `max_input_bytes`（当前 64 KiB）限制，输出受 `max_tokens`（当前 4096）限制，模型 token 用量写入候选测试证据。跨任务的费用预算和价格告警仍未实现；接入收费模型前仍需按实际价格补充。

WSL 至云服务器的 Tailscale 连接已用于真实沙箱任务。专用 CA、服务端/客户端证书、云端客户端证书指纹固定和独立 Worker 令牌已部署；证书轮换、到期告警和故障恢复演练仍未完成。不得将本地测试证书用于其他环境。

### 候选 Docker 隔离预检

`reporelay.sandbox_probe` 只在一次性容器中执行项目内固定的合成探测代码，不读取仓库、不调用模型，也不接收用户提供的命令或代码。预检使用本地 Docker Unix socket、明确指定的本地不可变镜像 ID、无网络、非 root、只读根目录、禁用 capabilities 和受限 tmpfs；不会拉取镜像。**镜像必须事先由操作者确认可信**。容器会在检查后按唯一标签核对并清理。

先自行确认本地可信 Python 镜像，查看其完整镜像 ID，再将第二条命令中的占位符替换为第一条命令输出的完整 `sha256:...` 值：

```bash
docker image inspect python:3.12-alpine --format '{{.Id}}'
uv run --no-sync python -m reporelay.sandbox_probe --image '<完整镜像ID>'
```

预检输出每项检查和阻塞原因。退出码 `0` 仅表示预检中列出的条件通过，`1` 表示某项条件不满足，`2` 表示执行或检查错误；**无论退出码为何，当前真实 Worker 均保持禁用**。该预检不替代 S9 完整验收，也不证明 Docker 与宿主机内核隔离；路径与链接逃逸、OOM、进程耗尽、取消、受限输出和 Worker 生命周期仍需验证。

2026-11-03 较早的本机合成预检发现 Docker 报告不支持 swap 限额；即使请求内存和 swap 均为 `128 MiB`，容器的 `memory.swap.max` 仍是 `max`。同日经用户确认本地镜像可信后重新预检，使用镜像 `sha256:1b668429b3511ab407d8e00648891631b0b1a4d7e15e3ca70f38ab5b91ad4ab4`，各项预检通过，包括 Docker 的 swap 支持、配置值和容器内 `memory.swap.max=0`。2026-11-04 Docker 重新启动后的复检又显示 `swap_limit_supported`、`configured_swap_limit` 和 `runtime_swap_limit` 均失败；其余预检项通过。当前原因尚未确认，swap 限制仍是阻塞项；**不得在宿主机或不完整隔离的容器中运行目标代码**。

`--memory-exhaustion` 可在基础预检全部通过后运行额外的固定合成内存耗尽探测：容器先核验其内存与 swap 限制，再由子进程申请内存，检查进程被杀及 cgroup 的 OOM 计数。该探测会消耗受限资源，须先经操作者批准可信镜像与本次执行。2026-11-04 最初尝试时 Docker socket 不存在；Docker 恢复后基础预检的 swap 限制失败，因此 OOM 探测仍未运行，不能依据离线单元测试宣称 OOM 限制已验收。

2026-11-04 用户报告在独立 Ubuntu 22.04 云服务器上使用镜像 `sha256:e6dae589c1c05976188fd3bd019afd091445fc533ed2ea29001beddc7368a9c8` 执行了基础合成预检，各项检查通过，包括容器内 swap 限额；用户提供的脚本 SHA-256 与各次本地版本一致。经用户批准，随后执行的合成 OOM、进程数耗尽和探测器超时清理分别报告 `memory_limit_enforced: true`、`pids_limit_enforced: true` 和 `timeout_cleanup_verified: true`；上述均为用户提供的输出，未运行真实仓库或模型，也不能替代 S9 完整验收。超时清理不验证 Worker 取消、失租或重启。云服务器本身为 Docker 提供 VM 边界，但容器仍与该云服务器共享内核；云主机、模型与真实数据的安全边界尚须确认。

### 离线快照检查基础

`reporelay.snapshot` 提供 gzip tar 快照离线检查与临时导入：先完整校验归档，再将普通文件写入私有临时目录；限制压缩及展开大小、条目数和文件大小，拒绝路径穿越、链接、特殊文件和冲突路径，并返回文件摘要。导入以不跟随链接的目录文件描述符逐级创建文件，调用结束后清理临时目录。调用方须提供可信父目录并防止同一操作系统身份并发修改；限制值也由调用方明确提供。当前功能未接入 GitHub、沙箱或 Worker，不能证明快照来源、提交 SHA、允许路径或子模块/LFS 内容；真实执行仍保持禁用。

安装令牌由 RepoRelay 外部受控流程签发并轮换，每次使用前都应验证它属于指定安装、只覆盖指定仓库且**所有权限均为只读**，然后通过绝对路径、当前用户所有且权限为 `600` 的普通文件提供；父目录应为可信且不可被其他用户写入。每次轮换同样需要核验，完成后才设置 `REPORELAY_GITHUB_TOKEN_READ_ONLY_ATTESTED=true`。代码会检查可访问仓库范围，并拒绝返回结果中明确暴露的写权限，但仅凭仓库列表**不能独立证明令牌所属安装或全部权限只读**；该标志是操作者声明，不是密码学证明。私钥、令牌或其他凭据不要写入聊天、样例、日志或命令行。

### 实际只读预检

2026-11-02，经用户单次授权，在 RepoRelay 外发出一次 GitHub 安装令牌签发 POST；RepoRelay 自身没有发出 GitHub POST。签发前通过 App 身份核对安装、账号及 Metadata、Issues、Contents 三项只读权限，并在签发请求和响应中限定一个授权演示仓库。随后用安装令牌和 RepoRelay 只读客户端核对唯一仓库、仓库状态、触发者 ID 及其 `admin` 基础权限；系统外只读查询也确认触发标签存在。

首次检查时该仓库没有开放的 Issue；用户随后创建并贴标的测试 Issue 已用于下述本地合成回放。尚未接收真实 Webhook，也没有进行真实影子执行。令牌是短期凭据；本地配置仍有必填项未配置，且只读声明保持为 `false`，启动前须重新核验当前令牌及所有运行条件。

### 阶段二独立数据库

经用户批准，当前环境已使用 [`deploy/phase2.compose.yaml`](deploy/phase2.compose.yaml) 创建独立 PostgreSQL 16 容器和数据卷 `reporelay-phase2-postgres-data`，仅监听 `127.0.0.1:55433`。数据库和应用 schema 均为 `reporelay_phase2`；应用使用非管理员角色，schema 已迁移至 `0005_phase2_routing`。阶段一测试容器和数据卷未改动。

本地 `.env.phase2.local` 和数据库密码文件均受限且不纳入 Git。Compose 只初始化数据库和管理员，不会在新数据卷中自动创建应用角色、应用密码或 schema；新环境必须由管理员另行建立受限应用角色及 schema，再确认目标后运行迁移。重启应保留现有卷；不得未经备份和确认删除卷或将阶段一测试库当作阶段二应用库。

```bash
docker compose --env-file .env.phase2.local -f deploy/phase2.compose.yaml ps
```

### 本地合成回放

在同一阶段二数据库中另建并迁移了 `reporelay_phase2_replay` schema，使用单独的本地 Webhook、操作者凭据和带 `phase2-local-replay` 前缀的来源；GitHub 授权使用同一个已核验的只读安装令牌。回放不与真实事件 schema 共用去重或 Issue 锁。使用 ASGI 本地测试客户端投递人工构造的事件时，错误签名被拒绝；不存在的 GitHub Issue 导致授权等待重试，没有创建任务。

随后使用用户手动准备的开放 Issue 进行合成回放；GitHub 当前 Issue、标签与触发者权限的只读核验通过，任务进入 `REAL_EXECUTION_NOT_CONFIGURED` 阻塞状态，没有运行模型或目标代码、产生执行证据或创建 PR。两次回放均未改动真实事件 schema。

这不是 GitHub 发出的 Webhook，合成载荷也不能证明真实标签操作者；不是完整的真实投递授权或真实影子执行。当前接口的 `simulation` 字段只区分阶段一与阶段二执行配置，**不能证明投递来自 GitHub**；回放数据必须保留在隔离 schema，不能作为真实投递证据。阶段一的 `reporelay.demo` 明确拒绝阶段二配置，避免将其模拟事件误发到阶段二。

### 本轮离线复评

> 以下为 2026-11-03 的历史离线记录，不代表 2026-11-05 的真实运行结果。最新结果见[阶段二验收结果](docs/PHASE_2_ACCEPTANCE_RESULTS.md)。

2026-11-03 在此前批准的专用 PostgreSQL 16 测试库中，使用独立随机 schema 完成全套回归：**133 项通过**，Ruff、mypy 和迁移模型一致性检查通过；有一条上游 Starlette `TestClient` 弃用警告。该离线复评未连接真实 GitHub、模型或目标仓库，未运行目标代码，也未迁移现有应用 schema。以下只是[验收矩阵](docs/PHASE_2_PRE_BUILD_ASSESSMENT.md#10-阶段二验证矩阵与通过标准)的局部证据，不代表完整项已验收：

| 项目 | 已覆盖的离线部分 | 尚需验证 |
|---|---|---|
| S1—S3 | 阶段一回归、旧授权快照与证据升级、跨阶段的事件和任务隔离 | 真实入口、真实投递和完整并发场景 |
| S4—S6 | 模拟 GitHub 的当前权限、仓库与 Issue 校验；失租结果丢弃、有界重试和人工恢复 | 真实 Issue 及投递的完整授权链、执行前再次授权及真实执行故障恢复 |
| S8 | GitHub 客户端仅允许固定主机的白名单 GET，拒绝其他路径和重定向 | 操作系统/出口级约束与全部阶段二组件的零写证明 |
| S9 | 固定合成 Docker 预检覆盖非 root、禁网、只读根目录、tmpfs、部分 cgroup 与容器清理 | 2026-11-04 复检 swap 限额未生效；完整隔离、资源及生命周期验收未完成 |
| S7、S10—S16 | 尚未完成真实补投、沙箱、模型、真实证据及演示验收 | 需要真实 Issue、隔离环境、模型、HTTPS 和经批准的测试及运维方案 |

> **阶段三：**构建前评估见 [docs/PHASE_3_PRE_BUILD_ASSESSMENT.md](docs/PHASE_3_PRE_BUILD_ASSESSMENT.md)，构建与真实验收报告见 [docs/PHASE_3_BUILD_REPORT_2026-11-05.md](docs/PHASE_3_BUILD_REPORT_2026-11-05.md)，运维步骤见 [docs/PHASE_3_OPERATIONS_RUNBOOK.md](docs/PHASE_3_OPERATIONS_RUNBOOK.md)。阶段三已完成真实 PR #9/#13/#15 验收和 P12 运维补齐；RepoRelay 不自动合并。  
> **瞬态故障恢复：**评估见 [docs/TRANSIENT_FAILURE_RECOVERY_ASSESSMENT.md](docs/TRANSIENT_FAILURE_RECOVERY_ASSESSMENT.md)，P0 修复报告见 [docs/TRANSIENT_FAILURE_RECOVERY_BUILD_REPORT_2026-11-05.md](docs/TRANSIENT_FAILURE_RECOVERY_BUILD_REPORT_2026-11-05.md)。  
> **缺陷修复记录：**Issue #16 首次真实执行中 Evidence JSONB 的 NUL 字节导致 Worker 退出；根因、修复、回归和真实验证见 [docs/BUGFIX_2026-11-05_I16_NUL_JSONB.md](docs/BUGFIX_2026-11-05_I16_NUL_JSONB.md)。  
> **重构模式：**阶段二 `agent:refactor` 的标签、Worker 判定、Evidence 和发布器改造见 [docs/REFACTOR_MODE_2026-11-05.md](docs/REFACTOR_MODE_2026-11-05.md)。  
> **基线超时修复：**死循环导致基线测试超时时的判定与发布器兼容见 [docs/BUGFIX_2026-11-05_BASELINE_TIMEOUT.md](docs/BUGFIX_2026-11-05_BASELINE_TIMEOUT.md)。  
> **飞书通知：**出站告警方案评估见 [docs/FEISHU_NOTIFICATION_ASSESSMENT_2026-11-06.md](docs/FEISHU_NOTIFICATION_ASSESSMENT_2026-11-06.md)。

## 阶段一环境与配置

需要 Python 3.12.3、`uv` 0.12.13 和**专用 PostgreSQL 16 测试数据库**。项目依赖由 `uv.lock` 锁定到官方 PyPI；初次安装可能联网，运行和测试不依赖真实 GitHub 或模型。`deploy/compose.yaml` 是仅绑定本机、固定镜像摘要的测试数据库配置；它不会自动拉取镜像，也不会自动启动。

当前工作区已在用户确认后准备独立数据库角色、应用 schema 和本机配置：

- `.env.phase1.local`：应用、Router、Worker 和演示所用的本地配置。
- `.env.phase1.test`：隔离测试数据库配置。
- `secrets/`：权限受限的本地凭据文件；这些文件及 `.env` 均被 Git 忽略。

在其他环境中，可分别复制 `config/runtime.env.example`、`config/test.env.example` 到上述本地文件，填写独立数据库、schema 和**绝对路径**。凭据应放在仅当前用户可读取的普通文件中（文件权限 `600`，目录权限 `700`），不要填进样例、命令行、日志或聊天。Webhook secret 与操作者 Bearer token 必须不同且各至少 16 字节；Bearer token 使用 ASCII 字母、数字和 `-._~+/`，可用随机 URL-safe token。空仓库或用户允许列表会拒绝接单；`fake` 后端必须显式配置。

应用角色需要连接专用数据库并拥有应用 schema；测试角色不应是超级用户，也不应有 `CREATEDB` 或 `CREATEROLE`，但需要在该**专用测试数据库**上有 `CREATE` 权限，以便为每个测试建立自己拥有的随机 schema。由数据库管理员在确认的测试实例中创建角色和 schema，例如：

```sql
CREATE ROLE reporelay_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE reporelay_test LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT CONNECT ON DATABASE reporelay_phase1_test TO reporelay_app, reporelay_test;
GRANT CREATE ON DATABASE reporelay_phase1_test TO reporelay_test;
CREATE SCHEMA reporelay_phase1_app AUTHORIZATION reporelay_app;
```

使用 `psql` 的 `\password reporelay_app` 和 `\password reporelay_test` 安全设置各自密码，再通过受限文件提供给程序；不要将密码写进 SQL 脚本。测试只在自己新建且拥有的 schema 中迁移，并以 `RESTRICT` 清理自己的对象；不会删除数据库、共享 schema、容器或数据卷。若没有专用数据库，完整验收不能通过。

## 启动与演示

在项目目录中安装锁定的依赖，并仅对确认的应用 schema 运行迁移：

```bash
uv sync --locked --group dev --default-index https://pypi.org/simple
uv run --no-sync --env-file .env.phase1.local alembic upgrade head
```

升级前应备份并确认目标 schema；迁移 `0005_phase2_routing` 不会自动应用到现有应用库，旧版程序和迁移后的 schema 不可混用。已有阶段二记录时迁移会拒绝降级，避免丢失真实/模拟来源；不得通过删除真实数据来强行降级。

分别在三个终端启动本地 API、Router 和 Worker：

```bash
uv run --no-sync --env-file .env.phase1.local uvicorn reporelay.api.app:app --host 127.0.0.1 --port 8000
uv run --no-sync --env-file .env.phase1.local reporelay-router
uv run --no-sync --env-file .env.phase1.local reporelay-worker
```

再运行本地演示，生成虚构事件并等待可查询的影子结果：

```bash
uv run --no-sync --env-file .env.phase1.local python -m reporelay.demo
```

演示只连接 `127.0.0.1`，使用配置的合成允许列表；若 Router 或 Worker 未启动，演示会明确超时而不会伪报成功。停止服务可在各自终端使用 `Ctrl+C`；服务不会自动删除持久化数据。

## 接口与恢复

| 接口 | 用途 |
|---|---|
| `POST /webhooks/github` | 对原始正文验签；事件与摘要提交后返回 `202`。无效签名、格式错误、超限、投递 ID 冲突及数据库故障分别返回 `401`、`400`、`413`、`409`、`503` |
| `GET /healthz`、`GET /readyz` | 分别检查进程存活和数据库迁移是否就绪 |
| `GET /events?source_id=...&delivery_id=...` | 按当前阶段与来源查询接收状态、决定和脱敏审计，包括拒绝与重放 |
| `GET /tickets/{id}`、`GET /tickets/{id}/audit` | 查询任务、拟执行动作、未运行证据及脱敏审计 |
| `POST /events/{id}/retry-authorization` | 对阶段二 `blocked` 授权事件进行认证、幂等人工重试，使用事件的 `route_version` 作为 `expected_version` |
| `POST /tickets/{id}/cancel`、`POST /tickets/{id}/retry` | 使用独立操作者 Bearer token、`Idempotency-Key` 和 JSON `{"expected_version": 版本号}` 进行管理 |

除 Webhook 与健康检查外的接口均需操作者认证。取消允许 `queued`、`running` 或 `blocked`；重试只允许 `blocked` / `failed`，会重新检查当前**模拟**策略并创建新的运行轮次。同一操作者、任务和操作的相同幂等键及相同请求返回原结果；请求内容不同时返回冲突。

阶段二授权重试接口的 POST 只发往 RepoRelay 本地管理接口，不发往 GitHub。查询 `/events` 可获得 `route_version`、尝试次数、下次可用时间及最近错误；重试使用 `Idempotency-Key` 请求头和 `{"expected_version": route_version}`。重试排队后，查询中的决定仍表示最近一次决定，直到新决定提交。限流事件仍遵守已记录的等待时间；没有明确限流头的 `403` 标记为“禁止访问或限流”并保守等待，不猜测具体原因。如果 GitHub 给出无法安全解析或超过自动重试上限的等待时间，必须由操作者先在 GitHub 外部核查恢复情况，再手动重试。阶段二任务本身的重试目前返回未配置执行环境，不执行模拟回退。

数据库使用唯一约束和短事务去重、接单与领取。默认租约 60 秒、心跳 15 秒、每轮最多 3 次尝试；租约过期后的安全模拟重试按 1、2、4 秒等退避，最多 30 秒。旧租约不能续期或提交结果。人工重试开启新轮次，不自动创建新的 Issue 任务代次。

## 验证与边界

```bash
uv lock --check --default-index https://pypi.org/simple
uv run --no-sync ruff format --check .
uv run --no-sync ruff check .
uv run --no-sync mypy src
uv run --no-sync --env-file .env.phase1.test pytest -q
```

仅运行不依赖数据库的测试可使用 `uv run --no-sync pytest -q tests/unit`。完整测试要求显式设置 `REPORELAY_TEST_DATABASE_ACK=isolated`，并连接非管理员角色的专用 PostgreSQL 16；缺失条件时测试失败，不会以跳过的集成测试冒充验收通过。

### 本次阶段一验收

2026-11-02 在 WSL2 x86_64、24 个逻辑 CPU、Python 3.12.3 和本机专用 PostgreSQL 16.15 上完成评估文档的 T1—T13：**57 个测试通过，无跳过**（22 个单元、32 个集成、3 个端到端）；锁文件、迁移一致性、Ruff 和 mypy 检查通过。PostgreSQL 的 `max_connections=100`、`shared_buffers=128MB`、`fsync=on`、`synchronous_commit=on`。100 条不同模拟事件通过进程内 HTTP 客户端逐条接入，最长单次响应约 **0.0119 秒**；这不是吞吐量或其他环境的性能承诺。

2026-11-05 阶段二实现后复测：同一套件全量 **213 项通过**，其中阶段一 T1—T13 测试无跳过、无回归；阶段二新增了真实接入、模型、沙箱和证据测试。

| 验收项 | 可复核的测试证据 |
|---|---|
| T1 | `tests/unit/test_foundation.py` 的官方签名向量；`test_ingest_router.py` 的签名、JSON、大小和数据最小化检查 |
| T2—T4 | `test_ingest_router.py` 的 10 次并发投递、重放、冲突、允许列表和假权限故障 |
| T5—T6 | `test_ingest_router.py` 的提交后响应丢失和路由事务中途注入故障 |
| T7—T8 | `test_worker_management.py` 的并发领取、心跳、租约过期、有限重试、取消及幂等人工重试 |
| T9 | `test_phase1_flow.py` 的成功、失败、重试路径与应用层出站拦截；`test_foundation.py` 的假 GitHub 写入拒绝 |
| T10—T11 | `test_ingest_router.py` 的数据库故障恢复、鉴权与就绪检查；`test_worker_management.py` 的未知任务和管理鉴权 |
| T12 | `test_phase1_flow.py` 的 100 次持久化和响应时限；可用 `pytest --junitxml=<路径>` 保留环境与延迟记录 |
| T13 | `test_migrations.py` 及完整测试中的独立 PostgreSQL schema 迁移；上述锁文件和检查命令 |

`test_processes.py` 还通过真实本机 HTTP 和独立 API、Router、Worker 进程验证演示及 Worker 退出后的恢复。测试有一条上游 Starlette `TestClient` 对 `httpx` 的弃用警告，不影响本次结果。

签名只覆盖正文，不覆盖投递 ID 和事件类型等请求头；摘要和 Issue 级去重不能证明从未见过的签名正文足够新鲜。测试中的出站拦截验证应用层行为，**不等于操作系统级网络隔离**。本地 HTTP 和单一操作者凭据只适用于受信任的本机环境，不应直接暴露公网；真实 Issue 事件的完整授权链尚未在目标仓库实测，模型、执行沙箱、发布与人工审查均未接入。
