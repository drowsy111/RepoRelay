# 飞书通知方案评估

> **日期：**2026-11-06  
> **范围：**RepoRelay 出站通知（告警、工单状态、PR 状态），不包含飞书入站命令/@机器人  
> **结论：推荐实施，优先做“本地告警接收器 → 飞书自定义机器人”单向通知**  
> **预计工作量：**1–1.5 个开发日（含测试和文档）

## 1. 结论

**推荐采用“本地告警接收器集中转发飞书”的方案。**

- Worker、云端保活等告警源继续把结构化告警发送到本地告警接收器；
- 接收器先写本地 JSONL 日志，再异步转发到飞书自定义机器人；
- 飞书只作为**通知渠道**，不参与工单状态机、不执行命令、不持有 GitHub 写令牌；
- 飞书发送失败不影响工单终局，本地告警日志仍是事实来源。

不推荐：

- 让 Worker 直接持有飞书 Webhook 并发送（凭证分散、重复实现）；
- 让飞书消息直接触发代码修复或绕过 GitHub 授权（扩大攻击面）；
- 当前阶段接入抖音机器人（平台能力与合规限制）。

## 2. 背景与目标

RepoRelay 当前已有本地告警链路：

```text
Worker / 云端保活
    → ops_alert.emit_alert
    → /var/log/reporelay/worker-alerts.jsonl
    → 本地告警接收器 /alert
    → /var/log/reporelay/alerts.jsonl
    → 可选通用 Webhook（REPORELAY_ALERT_WEBHOOK_URL_FILE）
```

目标：

1. 关键告警能在飞书群中及时看到；
2. 不影响现有 Worker、Router、Publisher 的行为；
3. 不把飞书凭证放到 Worker；
4. 发送失败可观测、可回退；
5. 不泄露令牌、Issue 正文、仓库内容或模型请求正文。

非目标：

- 飞书入站命令/@机器人触发任务；
- 飞书内 Approve/Merge；
- 抖音机器人；
- 替换现有本地告警日志。

## 3. 方案选项

| 方案 | 描述 | 优点 | 缺点 | 结论 |
|---|---|---|---|---|
| A. Worker 直连飞书 | Worker 的 `emit_alert` 直接 POST 飞书 | 实现短 | 凭证分散、每个告警源都要实现、失败重试复杂 | 不推荐 |
| B. 接收器集中转发 | 接收器写本地日志后异步发飞书 | 凭证集中、所有告警源统一、易测试 | 接收器停机时飞书延迟/丢失 | **推荐** |
| C. 独立通知服务 | 单独进程消费本地 JSONL 发飞书 | 完全解耦、可重放 | 多一个服务、文件轮转/游标复杂 | 二期可选 |
| D. 飞书应用机器人 | 租户应用 + 事件订阅 + 卡片 | 支持入站、交互卡片 | 需要应用审核、权限、Token 管理 | 入站阶段再评估 |

**选择 B**：改动最小、边界最清晰，且能覆盖 Worker 与云端保活两类告警源。

## 4. 推荐架构

```text
┌──────────────┐      ┌──────────────┐      ┌──────────────────┐
│ Worker       │      │ 云端保活      │      │ 其他告警源        │
│ emit_alert   │      │ curl /alert  │      │                  │
└──────┬───────┘      └──────┬───────┘      └────────┬─────────┘
       │                     │                       │
       └──────────────┬──────┴───────────────────────┘
                      ▼
            本地告警接收器 :8090
            ├─ 写 /var/log/reporelay/alerts.jsonl（事实来源）
            ├─ 立即返回 202
            └─ 后台线程 → 飞书自定义机器人 Webhook
                              │
                              ▼
                       飞书群（文本/卡片）
```

要点：

- 接收器先写本地日志，再投递飞书；
- 飞书投递在后台线程/有界队列中执行，不阻塞 `/alert` 响应；
- 飞书失败只记录状态，不改变 HTTP 202；
- 不在接收器里反向调用自己，避免回环。

## 5. 通知事件目录

| 事件 | 来源 | 严重度 | 飞书消息 |
|---|---|---|---|
| `TRANSIENT_RETRY_EXHAUSTED` | Worker | error | 重试耗尽，附 Ticket/Issue/原因/attempt |
| `TRANSIENT_RETRY_SCHEDULE_EXCEEDED` | Worker | error | 调度超限，附 Ticket/原因 |
| `SANDBOX_OUTCOME_UNKNOWN` | Worker | critical | 沙箱结果未知，提示先清理再人工重试 |
| `GATEWAY_HEALTH_FAILED` | 云端保活 | critical | API/沙箱健康检查失败 |
| `PUBLISH_DENIED` | Publisher（可选接入） | error | 发布被拒，附原因 |
| PR 已创建/等待审阅 | Publisher/API（可选） | info | PR 链接、Issue、验证模式 |
| 每日汇总 | 定时任务（可选） | info | 工单/失败/重试/PR 统计 |

一期只做前四类，避免告警噪音。

## 6. 飞书消息格式

### 6.1 文本消息（最小实现）

```json
{
  "msg_type": "text",
  "content": {
    "text": "[RepoRelay][ERROR] TRANSIENT_RETRY_EXHAUSTED\nTicket: <uuid>\nIssue: #21\nReason: SNAPSHOT_UNAVAILABLE_EXHAUSTED\nAttempt: 3/3"
  }
}
```

### 6.2 交互卡片（推荐）

```json
{
  "msg_type": "interactive",
  "card": {
    "header": {
      "title": {"tag": "plain_text", "content": "RepoRelay 告警"},
      "template": "red"
    },
    "elements": [
      {
        "tag": "div",
        "text": {
          "tag": "lark_md",
          "content": "**类型**：TRANSIENT_RETRY_EXHAUSTED\n**Ticket**：`<uuid>`\n**Issue**：#21\n**原因**：`SNAPSHOT_UNAVAILABLE_EXHAUSTED`"
        }
      },
      {
        "tag": "action",
        "actions": [
          {
            "tag": "button",
            "text": {"tag": "plain_text", "content": "打开工单"},
            "url": "https://github.com/drowsy111/agent-demo/issues/21"
          }
        ]
      }
    ]
  }
}
```

### 6.3 签名

飞书自定义机器人如启用签名校验，需要在请求体中加入：

```json
{
  "timestamp": "1730000000",
  "sign": "<base64 hmac>",
  "msg_type": "interactive",
  "card": {...}
}
```

签名算法按飞书官方规范：

```text
string_to_sign = f"{timestamp}\n{secret}"
sign = base64(hmac_sha256(key=string_to_sign, msg=""))
```

注意：

- `timestamp` 必须在飞书允许的时间窗口内；
- `secret` 只从权限 `600` 的受限文件读取；
- 不把 secret、Webhook URL 或签名写进日志；
- 具体字段以飞书当前官方文档为准。

## 7. 配置与密钥管理

建议新增（仅接收器读取）：

```text
REPORELAY_FEISHU_WEBHOOK_URL_FILE=/root/.config/reporrelay/creds/feishu-webhook-url
REPORELAY_FEISHU_SECRET_FILE=/root/.config/reporrelay/creds/feishu-signing-secret
REPORELAY_FEISHU_ENABLED=true
```

要求：

- 两个文件均为当前用户所有、权限 `600`、普通文件；
- Webhook URL 主机必须限制为飞书官方域名：
  - `open.feishu.cn`
  - 国际版 `open.larksuite.com`（如使用）
- 拒绝其他主机的 URL，避免 SSRF；
- 不在命令行参数、日志、聊天或样例中写入真实 URL/secret；
- 轮换 Webhook/secret 时只需更新文件，不重启接收器（或按实现要求重启）。

## 8. 可靠性与失败处理

| 场景 | 处理 |
|---|---|
| 飞书 5xx/超时 | 记录 `feishu_delivered=false`，按 1–3 次退避重试；不影响 202 |
| 飞书限流 | 遵守官方频率限制，合并/退避；丢弃时保留本地日志 |
| 接收器重启 | 已写本地日志的告警仍在；未投递的飞书消息可能丢失 |
| 接收器停机 | Worker 本地 `worker-alerts.jsonl` 仍保留；飞书延迟 |
| secret/URL 缺失 | 启动时记录 warning，禁用飞书转发，不影响本地告警 |
| 重复告警 | 一期接受；二期可加 `dedup_key` + 短窗口去重 |

设计原则：

> **本地日志是事实来源，飞书是尽力而为的通知副本。**

不在 Worker 的数据库事务内发送飞书；接收器的飞书投递也不阻塞 `/alert` 响应。

## 9. 安全与合规

- 飞书 Webhook URL 和 secret 仅接收器持有；
- Worker 不持有飞书凭证；
- 消息只包含：Ticket ID、Issue 编号、原因码、attempt、PR 链接；
- 不包含：令牌、私钥、Issue 正文、仓库文件、模型请求/响应正文；
- 飞书消息中的链接使用 GitHub 官方 URL；
- 入站阶段（二期）必须做：
  - 飞书签名/verification token/encrypt key 校验；
  - 群/租户/用户白名单；
  - 事件去重；
  - 不直接执行代码修改或合并；
  - 受控操作仍走现有管理 API + 审计。

## 10. 可观测性

- 本地告警日志保留 `kind`、`severity`、`message`、`details`、`delivered`；
- 接收器增加 `feishu_delivered` 字段和日志行；
- 建议指标：
  - 飞书发送成功/失败数；
  - 连续失败次数；
  - 各告警类型数量；
- 飞书自身故障时，不要通过飞书发送“飞书故障”告警，避免循环；写入本地日志即可。

## 11. 测试计划

### 单元测试

- 签名算法固定向量；
- 文本/卡片 JSON 结构；
- Webhook URL 主机白名单与 SSRF 拒绝；
- secret/URL 缺失时的降级；
- 消息内容不含敏感字段；
- 飞书失败不影响本地日志和 202。

### 集成测试

- 本地假飞书 HTTP 服务：接收请求、校验 timestamp/sign、返回 200；
- 通过接收器发送告警，断言本地日志 + 飞书请求；
- 模拟飞书 500/超时，断言 202 和失败状态；
- 现有本地告警回归。

### 手工验证

- 在飞书测试群配置自定义机器人；
- 发送 `TEST_FEISHU_ALERT`，确认卡片/文本可见；
- 关闭飞书 Webhook，确认本地日志仍正常、Worker 不受影响。

## 12. 实施步骤

| 步骤 | 内容 | 预计 |
|---|---|---|
| 1 | 接收器增加飞书配置读取与 URL 白名单 | 0.25 天 |
| 2 | 实现签名、文本/卡片格式化、后台投递 | 0.5 天 |
| 3 | 失败重试、日志字段、健康检查 | 0.25 天 |
| 4 | 单元/集成测试 | 0.5 天 |
| 5 | 飞书测试群验证、文档、上线检查 | 0.25 天 |
| **合计** | | **1–1.5 天** |

## 13. 验收标准

1. `TRANSIENT_RETRY_EXHAUSTED`、`TRANSIENT_RETRY_SCHEDULE_EXCEEDED`、`SANDBOX_OUTCOME_UNKNOWN`、`GATEWAY_HEALTH_FAILED` 能在飞书群看到；
2. 飞书发送失败时，本地 `/var/log/reporelay/alerts.jsonl` 仍有记录，Worker 工单终局不受影响；
3. 飞书消息不含令牌、Issue 正文、仓库内容或模型正文；
4. Webhook URL/secret 文件权限 `600`，不进入 Git；
5. 签名校验通过；
6. 全量测试通过；
7. 接收器 `/healthz` 正常，`/alert` 仍返回 202；
8. 现有告警接收器、Worker、Publisher 行为不回归。

## 14. 风险与开放问题

| 风险 | 缓解 |
|---|---|
| 飞书 Webhook/secret 泄露 | 受限文件、最小权限、轮换、日志脱敏 |
| 飞书限流/不可用 | 退避、合并、本地日志兜底 |
| 告警噪音 | 一期只发关键事件；severity 路由；二期去重 |
| 接收器成为单点 | 本地日志事实来源；二期独立通知服务/重放 |
| 卡片格式随飞书 API 变化 | 封装适配器、固定测试向量、官方文档跟踪 |
| 国际版域名差异 | 配置显式选择 feishu/larksuite 域名 |
| 飞书应用审核/权限 | 一期只用自定义机器人 Webhook，不依赖应用审核 |

开放问题：

1. 飞书群是测试群还是生产群？是否需要 @ 特定人？
2. 是否要求卡片按钮（打开工单/PR）？
3. 是否需要按 severity 分不同群？
4. 是否需要每日/每周汇总？
5. 是否计划后续做飞书入站命令（另立评估）？

## 15. 非目标

- 飞书入站 @机器人 触发任务；
- 飞书内 Approve/Merge；
- 抖音机器人；
- 替换本地告警日志；
- 在飞书中展示 Issue 正文或仓库代码。

## 16. 相关文档

- 运行手册 3.1：瞬态重试告警
- `src/reporelay/ops_alert.py`
- `src/reporelay/ops_alert_receiver.py`
- `docs/BUGFIX_2026-11-05_BASELINE_TIMEOUT.md`
- `docs/REFACTOR_MODE_2026-11-05.md`
