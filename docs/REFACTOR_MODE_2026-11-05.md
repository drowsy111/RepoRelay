# 阶段二重构模式（agent:refactor）实现记录

> **日期：**2026-11-05  
> **状态：**代码、单元测试、PostgreSQL 集成测试、真实 DeepSeek 端到端（Issue #19）完成  
> **范围：**阶段二 `phase2_real_shadow`，不改变阶段一模拟行为  
> **数据库迁移：**无

## 1. 背景

Issue #18 是一次性能重构任务：

- 目标代码：`multiply(a, b)` 使用 `for` 循环累加；
- Issue 要求：不引入新库，用数学运算特性重构；
- 沙箱基线测试：**通过**（重构任务本来就应该测试全绿）；
- 候选测试：**通过**；
- DeepSeek 候选补丁：`return a * b`，正确识别循环并完成 O(1) 重构。

但旧流程把“基线失败 → 候选通过”作为有效修复的定义，因此 Issue #18 被标记为：

```text
shadow_completed / NOT_REPRODUCED
```

补丁和 token 用量已记录，但不会创建 `create_pull_request` Operation，发布器无法接管。

用户选择**流程侧方案 2**：新增 `agent:refactor` 标签，允许“基线通过 + 候选通过 + 补丁非空”进入人工审阅并生成 planned 发布操作。

## 2. 设计

### 2.1 触发标签

- 新增 `REPORELAY_REFACTOR_TRIGGER_LABEL`，默认 `agent:refactor`（`config.py:192`）。
- 仅阶段二接受该标签；阶段一仍只接受 `agent:fix`。
- 两个标签必须不同，否则启动校验失败（`config.py:332-336`）。
- `Mandate.snapshot.authorization.trigger_label` 记录事件实际标签，便于审计。

### 2.2 Router/GitHub 授权

- `policy._local_decision` 在阶段二接受 `agent:refactor`（`policy.py:25-29`）。
- `GitHubReadOnlyAuthorization.authorize` 按事件实际标签检查 Issue 当前标签是否仍存在（`github_readonly.py:264-270`）：
  - 事件标签是 `agent:fix` → 检查 `agent:fix`；
  - 事件标签是 `agent:refactor` → 检查 `agent:refactor`。
- 标签被移除时仍返回 `LABEL_REMOVED`，不会误放行。

### 2.3 Worker 执行

`_process_real_shadow` 从 Mandate 快照读取标签：

```python
refactor = normalized.label == settings.refactor_trigger_label
```

`_interpret_sandbox_result` 增加 `refactor: bool = False` 参数（`worker.py:938-961`）：

| 沙箱结果 | 结果 |
|---|---|
| 基线 exit `0` + 候选 exit `0` + 补丁非空 | `shadow_completed / REFACTOR_NEEDS_HUMAN_REVIEW`，`result=refactor_needs_human_review`，operation=True |
| 基线 exit `!= 0` | `failed / REFACTOR_BASELINE_FAILED`，`result=refactor_baseline_failed`，operation=False |
| 基线 exit `0` + 候选 exit `!= 0` | `failed / REFACTOR_CANDIDATE_FAILED`，`result=refactor_candidate_failed`，operation=False |

继续强制：

- 基线/候选树摘要与 Worker 计算值一致；
- `candidate_files` 中补丁路径的 SHA-256 一致；
- 补丁路径在 allowed/forbidden 策略内；
- `diff.strip()` 非空（`MODEL_PATCH_EMPTY` 在沙箱前拦截）。

Evidence 的 `detail.mode` 对基线/候选均记录 `refactor`，便于查询区分。

### 2.4 发布器

`PublishGate` 支持两种结果（`publisher.py:234-260`）：

| `ticket.result` | 基线要求 | 候选要求 |
|---|---|---|
| `candidate_needs_human_review` | `failed_as_expected`，exit != 0 | `passed`，exit == 0 |
| `refactor_needs_human_review` | `passed`，exit == 0 | `passed`，exit == 0 |

两种模式共用：

- 基线/候选 base SHA 匹配；
- 候选树摘要存在且与基线不同；
- 补丁存在、路径允许、大小限制、无 NUL；
- `detail.patch_path` 与补丁路径一致。

PR 标题：

```text
[RepoRelay] Refactor issue #N
```

PR 正文增加：

```text
- Validation mode: `refactor` (baseline and candidate tests passed)
- Baseline test exit code: `0` (passed)
```

分支前缀仍使用现有 `reporelay/fix-issue-`；未单独引入重构分支前缀。

## 3. 结果矩阵

```text
agent:refactor Issue
  → Router 授权通过
  → Worker 拉取快照 + DeepSeek 补丁
  → 沙箱基线测试（必须 exit 0）
  → 沙箱候选测试（必须 exit 0）
  → 树摘要/补丁路径校验
  → shadow_completed / REFACTOR_NEEDS_HUMAN_REVIEW
  → Operation(create_pull_request, planned)
  → 发布器 PublishGate 通过
  → 人工审阅 PR
```

失败时不会产生 Operation，也不会创建 PR。

## 4. 变更文件

| 文件 | 变更 |
|---|---|
| `src/reporelay/config.py` | 新增 `refactor_trigger_label` 字段、环境变量和校验 |
| `src/reporelay/policy.py` | 阶段二接受 `agent:refactor` |
| `src/reporelay/github_readonly.py` | 按事件实际标签检查标签是否仍存在 |
| `src/reporelay/router.py` | `authorization.trigger_label` 记录实际事件标签 |
| `src/reporelay/worker.py` | 重构模式识别、结果分类、Evidence `mode` |
| `src/reporelay/publisher.py` | 支持 `refactor_needs_human_review`、重构 PR 标题/正文 |
| `config/phase2.runtime.env.example` | 增加 `REPORELAY_REFACTOR_TRIGGER_LABEL` |
| `docs/PHASE_3_OPERATIONS_RUNBOOK.md` | 新增 7.2 重构任务运维说明 |
| `README.md` | 增加重构模式说明 |

## 5. 测试

新增测试：

| 测试 | 覆盖 |
|---|---|
| `test_refactor_label_is_accepted_in_phase_two` | Router 阶段二标签策略 |
| `test_refactor_label_is_authorized_when_present` | GitHub 授权读取实际标签 |
| `test_refactor_accepts_passing_baseline_and_candidate` | 双通过 → 有效重构 |
| `test_refactor_rejects_failing_baseline` | 基线失败 → `REFACTOR_BASELINE_FAILED` |
| `test_refactor_rejects_failing_candidate` | 候选失败 → `REFACTOR_CANDIDATE_FAILED` |
| `test_valid_refactor_is_publishable` | 发布器允许重构结果 |
| `test_refactor_baseline_must_pass` | 发布器拒绝基线未通过 |
| `test_refactor_candidate_must_pass` | 发布器拒绝候选未通过 |
| `test_refactor_label_accepts_passing_baseline_and_records_operation` | PostgreSQL 集成：双通过 + planned Operation + Evidence mode |
| `test_refactor_label_requires_passing_baseline` | PostgreSQL 集成：基线失败 + 无 Operation |

全量结果：

```text
pytest: 335 passed, 1 warning
ruff check: 通过
ruff format --check: 通过
mypy src/reporelay: 通过
```

唯一警告为上游 Starlette `TestClient` 弃用提示。

## 6. 部署状态

2026-11-05 本地时间 22:33 已重启：

| 服务 | PID（重启时） | 说明 |
|---|---:|---|
| Router | 171062 | 已加载 `agent:refactor` 标签策略 |
| Worker | 171058 | 已加载重构执行逻辑 |
| API | 171061 | `/readyz` 正常 |

运行环境已确认：

```text
REPORELAY_PROFILE=phase2_real_shadow
REPORELAY_MODEL_BACKEND=deepseek
REPORELAY_TRIGGER_LABEL=agent:fix
REPORELAY_REFACTOR_TRIGGER_LABEL=agent:refactor
```

重启前确认无 queued/running Assignment。

## 7. 真实验收（Issue #19，已完成）

2026-11-05，真实 GitHub Issue #19 使用 `agent:refactor` 标签完成端到端：

| 项目 | 值 |
|---|---|
| Issue | #19《重构优化 multiply 函数》 |
| 标签 | `agent:refactor` |
| Event | `labeled`，`processed`，route_attempts 1，无错误 |
| Ticket | `f507343d-d09b-4244-831f-264e06c3b939` |
| base_sha | `2007f9eab11738457f6651e132c4059a248b575c` |
| 基线测试 | `passed`，exit `0`，3 个测试全通过 |
| 候选测试 | `passed`，exit `0`，3 个测试全通过 |
| `detail.mode` | `refactor` |
| `detail.model` | `deepseek-flash` |
| token 用量 | prompt 347 + completion 53 = **400** |
| Ticket 结果 | `shadow_completed / REFACTOR_NEEDS_HUMAN_REVIEW` |
| `ticket.result` | `refactor_needs_human_review` |
| Operation | `create_pull_request / planned` |
| 发布器 dry-run | `allowed=true`，`reason=READY`，标题 `[RepoRelay] Refactor issue #19` |

候选补丁：

```python
def add(a: int, b: int) -> int:
    return a + b

def multiply(a: int, b: int) -> int:
    return a * b
```

diff 明确删除了 `for _ in range(abs(b))` 加法循环。基线树摘要 `54855c23...` 与候选树摘要 `0b10e4fb...` 不同，树摘要校验通过。

发布器 dry-run 分支：

```text
reporelay/fix-issue-19-f507343d
```

**正式发布（2026-11-05，经用户授权）：**

```text
reporelay-publisher --ticket f507343d-d09b-4244-831f-264e06c3b939 --execute
→ status: published
→ reason: PR_CREATED
→ PR: #20
→ branch: reporelay/fix-issue-19-f507343d
→ commit: b7770d7935e1c3e6911bc9107f62e7651d2c66a2
→ PR URL: https://github.com/drowsy111/agent-demo/pull/20
```

发布后状态：

- Ticket：`awaiting_review / PR_CREATED`，`result=pull_request_created`，version 4；
- Subscription：PR #20，`state=open`，`evidence_valid=true`；
- Operation：`create_pull_request / confirmed`，external_id `20`；
- Audit：`publish_started`、`publish_completed / PR_CREATED`。

PR 由人工审阅并合并；RepoRelay 未自动合并。

## 8. 运维注意

- `agent:refactor` 只在阶段二生效；阶段一不会创建重构工单。
- 基线测试必须全绿；如果出现 `REFACTOR_BASELINE_FAILED`，先检查目标仓库测试环境。
- 重构成功与其他 `shadow_completed` 一样需要人工审阅，不会自动合并。
- 现有 Ticket #16 已取消；Ticket #18 保留为 `NOT_REPRODUCED` 证据记录，不发布。
- GitHub 安装令牌有效期至 `2026-11-05T14:56:57Z`；过期后需重新签发。

## 9. 相关文档

- P0 瞬态恢复报告：`docs/TRANSIENT_FAILURE_RECOVERY_BUILD_REPORT_2026-11-05.md`
- NUL/JSONB 缺陷修复：`docs/BUGFIX_2026-11-05_I16_NUL_JSONB.md`
- 运行手册 7.2：`docs/PHASE_3_OPERATIONS_RUNBOOK.md`
