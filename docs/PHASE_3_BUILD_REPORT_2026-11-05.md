# RepoRelay 阶段三构建与真实 PR 报告

> **日期：**2026-11-05  
> **范围：**数据模型、状态机、写入客户端、发布门槛、发布器、P8/P9 后续事件、发布器 CLI、P1—P13 测试和首次真实 PR。  
> **边界：**已配置真实写身份并创建 PR #9；**没有调用合并接口，没有自动合并**。  
> **依据：**[阶段三构建前评估](./PHASE_3_PRE_BUILD_ASSESSMENT.md)

## 1. 已完成

| 项目 | 内容 |
|---|---|
| 迁移 `0008_phase3_delivery` | `operation` 增加 `sequence/external_id/input_digest/result/verified_at/created_at` 和预期动作唯一约束；`evidence.candidate_patch`；新增 `subscription` 表 |
| 迁移 `0009_phase3_ticket_states` | Ticket 检查约束放开 `publishing/awaiting_review/completed/closed_unmerged`；活动任务唯一索引加入交付状态 |
| 迁移 `0010_pr_evidence_validity` | `subscription.evidence_valid`；PR head 变化时旧证据失效 |
| 状态机 | `shadow_completed → publishing`；`publishing → awaiting_review/blocked/failed/cancelled`；`awaiting_review → completed/closed_unmerged` |
| 写入客户端 `github_write.py` | 只开放分支引用、Blob、Tree、Commit、PR 查询/创建的固定端点；仅 GET/POST；无合并、强推、删除或通用写方法；拒绝路径/分支穿越 |
| 发布门槛 `publisher.PublishGate` | 校验阶段、状态、结果、仓库、基准 SHA、基线/候选证据、树摘要、完整候选补丁、允许/禁止路径、补丁大小和已有订阅 |
| 发布器 `publisher.publish_ticket` | 操作账本、`publishing` 状态、分支/提交/PR 创建、已有 PR 复用、未知结果阻塞、订阅写入和审计 |
| P8/P9 `followup.py` | `pull_request`、`pull_request_review`、`check_run`、`issue_comment` 归一化和订阅关联；head 变化使 `evidence_valid=false`；merged/closed 状态转换；未知 PR 阻塞待人工 |
| 发布器 CLI | `python -m reporelay.publisher --ticket <id>` 默认 dry-run，`--execute` 才创建分支/提交/PR；另有 `reporelay-publisher` 脚本入口 |
| 真实环境 | 迁移 `0010` 已应用到真实库；API/Router `readyz=200`；真实 PR #9、#13、#15 已创建并完成后续事件处理 |
| 运维 | 写令牌自动轮换、只读令牌人工轮换、本地告警接收器和云端保活告警、备份恢复演练、Actions 检查和[运行手册](./PHASE_3_OPERATIONS_RUNBOOK.md) |
| 测试 | **277 项通过**；Ruff、mypy 通过 |

## 2. 首次真实 PR

| 项目 | 值 |
|---|---|
| Ticket | `a735f5a7-79ed-4ea9-a067-5bee3b85a0d9`，Issue #8 |
| 分支 | `reporelay/fix-issue-8-a735f5a7` |
| 提交 | `c2b50f0994ef6163a29b7d7c6adb096c7d3c3211` |
| PR | https://github.com/drowsy111/agent-demo/pull/9 |
| 变更 | `calc.py`，+1 / -1 |
| 状态 | GitHub 记录 **merged**，merge commit `2322b717ebd366e0abe514f9e7d01b075b51dab1`；`main` 后来被重置到 `4d20461`，该 merge commit 不在 main 历史，PR #15 已重新包含 add 修复 |
| 工单 | `completed / pull_request_merged`（合并事件未投递，经 GitHub API 核验后人工对账） |
| 订阅 | PR 9，branch、base SHA、head SHA、`state=merged`、`evidence_valid=true` |
| 操作 | `create_pull_request` 确认，外部 ID `9`；审计 `reconcile_pull_request / PR_MERGED_VERIFIED` |

PR 正文包含 Issue、基准提交、变更路径、基线/候选退出码和候选树摘要；没有自动合并。

**注意：**后续核验发现 `main` 被重置到 `4d20461`，PR #9 的 merge commit `2322b71...` 不在当前 main 历史中；PR #9 在 GitHub 仍记录为 merged。用户已确认：重置是临时将 Ruleset 设为 Disabled 期间人为强推造成的，属于操作失误，不是系统保护失效；Ruleset 已恢复 Active，之后强推被 GH013 拦截。

## 2.1 第二个真实 PR（closed_unmerged）

| 项目 | 值 |
|---|---|
| Ticket | `ca1ba52c-7377-484c-9e43-3a0a0b73db13`，Issue #12 |
| 分支 | `reporelay/fix-issue-12-ca1ba52c` |
| 提交 | `293044eca501e407c16704acee72dcfd143c99f8` |
| PR | https://github.com/drowsy111/agent-demo/pull/13 |
| 变更 | `calc.py`，+1 / -1 |
| 状态 | **closed，merged=false**；`main` 仍为 `4d20461...` |
| 工单 | `closed_unmerged / pull_request_closed_unmerged` |
| 订阅 | PR 13，`state=closed`，`evidence_valid=true` |
| 真实事件 | opened、review_comment、review（submitted/edited）、closed 均 202 并被关联处理；审计包含 `PULL_REQUEST_UPDATED`、`PR_REVIEW_RECORDED`、`PR_REVIEW_COMMENT_RECORDED`、`PULL_REQUEST_CLOSED_UNMERGED` |

这次是事件驱动的真实后续事件处理；PR 由用户 Approve 后关闭不合并，RepoRelay 没有自动合并。

## 2.2 第三个真实 PR（Head 变更 + 合并）

| 项目 | 值 |
|---|---|
| Ticket | `91d0e554-f96d-4335-9c82-58a98e1569a5`，Issue #14 |
| 分支 | `reporelay/fix-issue-14-91d0e554` |
| 初始提交 | `170ea74fa74c4ad4d0b0a840e99b6b674d035486` |
| Head 变更后提交 | `794075fb0c55f8a831fcd0d8ee934a80e0656ae0` |
| PR | https://github.com/drowsy111/agent-demo/pull/15 |
| 变更 | `calc.py`，+1 / -1，随后追加一行无害注释 |
| PR 状态 | **merged**；merge commit `88e0dad58d134f28f8b972da82e8a1bcdbb3a00c`；当前 `main` 指向该提交 |
| 工单 | `completed / pull_request_merged` |
| 订阅 | PR 15，`state=merged`，`head_sha=794075...`，`evidence_valid=false` |
| 真实事件 | opened、synchronize、review、closed；审计包含 `PULL_REQUEST_UPDATED`、`PULL_REQUEST_HEAD_CHANGED`、`PR_REVIEW_RECORDED`、`PULL_REQUEST_MERGED` |

Head 变化后旧测试证据被标记为过期；用户仍人工 Approve 并合并，因此 `evidence_valid=false` 被保留，明确表示最终合并树未被原候选测试覆盖。RepoRelay 没有调用合并接口。

## 3. P1—P13 状态

| 编号 | 状态 | 说明 |
|---|---|---|
| P1 写身份和边界 | 通过 | 独立 App `5622605` / 安装 `178802722`，权限 `contents: write`、`pull_requests: write`、`metadata: read`，仅 `agent-demo`；私钥在 WSL，云端副本已删除 |
| P2 分支保护 | 通过（用户确认） | Ruleset 恢复 Active 后，管理员强推 `main` 被 GH013 拦截。`main` 重置发生在用户临时 Disabled 的窗口内，是人为操作，不是保护失效；Ruleset 已恢复 Active 且不再关闭。App API 读保护返回 403 是发布 App 没有管理员权限，属预期 |
| P3 正常发布门槛 | 通过 | Issue #8 的真实证据通过门槛；真实分支/提交/PR 已创建 |
| P4 禁止改动 | 通过 | `.github/**`、`test_calc.py`、未允许路径和超限补丁被拒绝 |
| P5 幂等与重复 | 通过 | 已有 PR 复用，不重复创建 Blob/Tree/Commit/Ref/PR；操作和订阅只写一次 |
| P6 未知结果 | 通过 | 写入传输不可用时操作 `unknown`、Ticket 阻塞、无订阅；不盲目重试 |
| P7 发布前撤销 | 通过 | `recheck` 返回 false 时拒绝发布，不产生写入 |
| P8 PR 后续事件 | 通过（真实事件） | PR #13 的 opened、review_comment、review、closed 均 202 并关联处理；Ticket #12 变为 `closed_unmerged`；非 RepoRelay 的 PR #11 事件被正确记录为 `blocked / UNKNOWN_PULL_REQUEST` |
| P9 头部变化失效 | 通过 | PR #15 真实 synchronize 后 `head_sha` 更新、`evidence_valid=false`，审计 `PULL_REQUEST_HEAD_CHANGED`；最终合并保留过期标记 |
| P10 人工审查与不自动合并 | 通过 | PR #13 由用户 Approve 后关闭不合并；PR #9 由用户合并；RepoRelay 没有合并接口，也没有自动合并 |
| P11 失败交还人工 | 通过 | 门槛拒绝、权限撤销、写入失败、未知结果均阻塞并记录 |
| P12 运维与审计 | 通过（本地告警） | 写令牌自动轮换并验证复用；只读令牌人工轮换；云端保活经本地告警接收器写入结构化告警日志，真实 `GATEWAY_HEALTH_FAILED` 已验证；当前备份恢复计数一致；Actions 无工作流；运行手册已建立。未配置第三方分页，如需要可设置 `REPORELAY_ALERT_WEBHOOK_URL_FILE` |
| P13 真实 PR 演示 | 通过（含证据过期合并） | PR #9 合并（人工对账 `completed`）；PR #13 事件驱动关闭不合并（`closed_unmerged`）；PR #15 事件驱动批准并合并（`completed`，`evidence_valid=false`） |

## 4. 测试

```bash
uv run --no-sync --env-file .env.phase1.test pytest -q
uv run --no-sync ruff format --check .
uv run --no-sync ruff check .
uv run --no-sync mypy src
```

当前结果：**277 passed**，Ruff 和 mypy 通过。

## 5. 仍待完成

1. 可选：配置第三方 HTTPS 分页 webhook（当前使用本地告警日志和云端 journal）。
2. Issue #10 / PR #11 可清理；PR #11 的关闭事件已被记录为 `UNKNOWN_PULL_REQUEST`（无订阅），不会改变 Ticket。
3. 可补一次“head 变化后重新测试再合并”的样本，避免合并树只由人工审查覆盖；当前 PR #15 的 `evidence_valid=false` 已如实保留。

## 6. 安全边界

- 写身份、私钥和短期写令牌只用于本地发布器；云端沙箱和 Worker 不持有写令牌。
- 发布私钥在 WSL，权限 `600`；云端副本已删除。
- 写令牌仅 `agent-demo`，权限为 `contents: write`、`pull_requests: write`、`metadata: read`；最近一次轮换后有效期至 `2026-11-05T12:20:20Z`，发布器执行前自动检查/刷新。
- 只读令牌最近一次有效期至 `2026-11-05T12:23:16Z`，权限包含 `pull_requests: read`、`checks: read`；按运行手册人工轮换。
- PR #9 在 GitHub 记录为 merged；RepoRelay 没有调用合并接口。合并事件未投递，Ticket #8 经操作者人工对账为 `completed`。当前 `main` 被重置到 `4d20461`，用户确认是 Ruleset Disabled 期间人为强推造成，不是系统保护失效。
- PR #13 已关闭不合并；Ticket #12 `closed_unmerged`，事件驱动记录完整。
- 写入客户端没有合并、强推、删除或通用写方法。
- 发布器 CLI 默认 dry-run，只有显式 `--execute` 才写入。
- 只读安装权限已更新为 `pull_requests: read`、`checks: read`；新后续事件会正常投递。
