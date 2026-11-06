# 缺陷修复记录：死循环导致基线测试超时，Worker 误判 SANDBOX_TIMEOUT

> **日期：**2026-11-05  
> **触发场景：**Issue #21（`agent:fix`，复合型 Bug：除零异常 + 阶乘死循环）  
> **严重级别：**P0（有效修复无法进入人工审阅）  
> **状态：**已修复、已回归、真实端到端验证通过

## 1. 问题现象

Issue #21 的 base 代码：

```python
def safe_divide(a: float, b: float) -> float:
    return a / b

def factorial(n: int) -> int:
    result = 1
    while n > 0:
        result *= n
    return result
```

测试包含 `safe_divide(10, 0)` 和 `factorial(5)`。基线测试执行时：

1. `test_factorial` 先进入死循环；
2. 沙箱在 `timeout_seconds=120` 后终止基线容器；
3. 沙箱返回 `baseline.timed_out=true`；
4. 旧 Worker 逻辑在 `_interpret_sandbox_result` 中对任意 timeout 直接抛出：

```text
_ExecutionFailure("SANDBOX_TIMEOUT")
```

结果：

```text
Ticket: blocked / SANDBOX_TIMEOUT
Operation: 无
```

候选补丁实际上已经生成并可由沙箱执行，但 Worker 在基线 timeout 处提前失败，未记录候选测试和 planned 发布操作。

**根因：** 旧流程只把“基线非零退出”视为缺陷复现；死循环的复现形式是“基线超时”，被误判为沙箱基础设施故障。

## 2. 修复语义

### 2.1 Worker

`_interpret_sandbox_result`（`worker.py:869-980`）：

- `candidate.timed_out=true` → 仍按 `SANDBOX_TIMEOUT` 失败；
- `baseline.timed_out=true` 且 **非重构任务**：
  - 不提前失败；
  - 若候选测试 `exit_code=0` → `shadow_completed / CANDIDATE_NEEDS_HUMAN_REVIEW`；
  - 若候选测试非零 → `failed / CANDIDATE_TEST_FAILED`；
  - 基线 Evidence 为 `status=timeout`、`exit_code=None`、`detail.timed_out=true`；
  - 候选 Evidence 增加 `detail.baseline_timed_out=true`。
- `baseline.timed_out=true` 且 **重构任务**：
  - 仍按 `REFACTOR_BASELINE_FAILED` 失败；
  - 重构要求基线测试通过，不接受超时。

安全约束保持不变：

- 候选测试必须 `passed` 且 `exit_code=0`；
- 基线/候选树摘要必须与 Worker 计算值一致；
- 候选树摘要必须与基线不同；
- 补丁必须非空，路径在 allowed/forbidden 策略内；
- 候选测试本身超时仍直接失败。

### 2.2 Publisher

`PublishGate`（`publisher.py:247-275`）在普通修复模式下接受两种基线复现证据：

- `failed_as_expected` + `exit_code != 0`；
- `timeout` + `exit_code is None` + `detail.timed_out is true`。

重构模式仍严格要求基线 `passed` + `exit_code=0`。

PR 正文对超时基线明确标注：

```text
- Baseline test exit code: `timeout` (timed out (reproduced))
```

避免人工审阅者把超时看成普通失败。

## 3. Issue #21 真实验证

### 3.1 首轮（旧 Worker）

```text
Ticket run 1: blocked / SANDBOX_TIMEOUT
```

旧 Worker 在基线死循环超时后直接失败，未生成 Operation。

### 3.2 run 2（修复后 Worker）

| 项目 | 值 |
|---|---|
| Issue | #21《修复计算模块的除零异常与阶乘死循环》 |
| 标签 | `agent:fix` |
| Ticket | `4b8caebb-901b-4ee7-9e21-cca1f340744d` |
| base_sha | `a7b5fe1dff4d023b23c525dc33e88ad7dc124b64` |
| 基线 Evidence | `timeout`，exit `None`，`timed_out=true` |
| 候选 Evidence | `passed`，exit `0`，5 个测试全通过 |
| `detail.mode` | `fix` |
| `detail.model` | `deepseek-flash` |
| token 用量 | prompt 583 + completion 144 = **727** |
| `detail.baseline_timed_out` | `true` |
| Ticket 结果 | `shadow_completed / CANDIDATE_NEEDS_HUMAN_REVIEW` |
| `ticket.result` | `candidate_needs_human_review` |
| Operation | `create_pull_request / planned` |
| 发布器 dry-run | `allowed=true`，`reason=READY`，标题 `[RepoRelay] Fix issue #21` |

DeepSeek 候选补丁：

```python
def safe_divide(a: float, b: float) -> float:
    if b == 0:
        return 0.0
    return a / b

def factorial(n: int) -> int:
    if n <= 0:
        return 1
    result = 1
    while n > 0:
        result *= n
        n -= 1
    return result
```

Diff 明确：

- 增加 `if b == 0: return 0.0`；
- 增加 `if n <= 0: return 1`；
- 在 `while` 循环内补上缺失的 `n -= 1`。

候选测试输出：

```text
test_add_negative ... ok
test_add_positive ... ok
test_factorial ... ok
test_multiply ... ok
test_safe_divide ... ok
Ran 5 tests ... OK
```

发布器 dry-run：

```json
{
  "allowed": true,
  "reason": "READY",
  "branch": "reporelay/fix-issue-21-4b8caebb",
  "title": "[RepoRelay] Fix issue #21",
  "patch_path": "calc.py"
}
```

### 3.3 正式发布（经用户授权）

第一次 `--execute` 时，发布器的最终 GitHub 授权复核发现只读安装令牌已过期，返回：

```text
status: denied
reason: AUTHORIZATION_REVOKED
```

该失败发生在任何写操作之前；GitHub 上确认没有创建分支或 PR。重新签发只读令牌后重试：

```text
status: published
reason: PR_CREATED
PR: #22
branch: reporelay/fix-issue-21-4b8caebb
commit: 176b8e7dc52c624d8fafea2a1f52e618cdf7cd47
PR URL: https://github.com/drowsy111/agent-demo/pull/22
```

发布后状态：

- Ticket：`awaiting_review / PR_CREATED`，`result=pull_request_created`；
- Subscription：PR #22，`state=open`，`evidence_valid=true`；
- Operation：`create_pull_request / confirmed`，external_id `22`；
- Audit：保留一次 `publish_denied / AUTHORIZATION_REVOKED` 记录和最终 `publish_completed / PR_CREATED`；
- PR 正文明确标注基线 `timeout (timed out (reproduced))`。

PR 由人工审阅并合并；RepoRelay 未自动合并。

## 4. 变更文件

| 文件 | 变更 |
|---|---|
| `src/reporelay/worker.py` | 允许普通修复任务的基线超时复现；候选超时仍失败；重构仍拒绝基线超时 |
| `src/reporelay/publisher.py` | 接受 `timeout + timed_out=true` 基线证据；PR 正文标注超时复现 |
| `tests/unit/test_worker_classification.py` | 基线超时成功、候选失败、重构拒绝基线超时 |
| `tests/unit/test_publish_gate.py` | 超时基线可发布、缺少 timed_out 标记拒绝、重构拒绝超时基线 |
| `tests/integration/test_phase2_retry.py` | PostgreSQL 集成：基线超时 + 候选通过 → planned Operation |

## 5. 测试结果

```text
pytest: 342 passed, 1 warning
ruff check: 通过
ruff format --check: 通过
mypy src/reporelay: 通过
```

唯一警告为上游 Starlette `TestClient` 弃用提示。

## 6. 运维注意

1. 本次修复只改 Worker 和 Publisher，无数据库迁移；Worker 已重启加载新逻辑。
2. 基线超时只对 `agent:fix` 生效；`agent:refactor` 仍要求基线测试通过。
3. 候选测试超时仍直接 `SANDBOX_TIMEOUT`，不会生成发布操作。
4. 超时基线的 PR 正文会标注 `timed out (reproduced)`，人工审阅时需确认超时确由目标缺陷导致，而非测试环境过慢。
5. GitHub 只读安装令牌已于 `2026-11-05T14:56:57Z` 到期；后续新事件需重新签发。
6. Issue #21 的 run 1 保留 `blocked / SANDBOX_TIMEOUT` 记录作为对照；run 2 的 Evidence 为最终有效结果。

## 7. 相关文档

- 重构模式：`docs/REFACTOR_MODE_2026-11-05.md`
- NUL/JSONB 缺陷修复：`docs/BUGFIX_2026-11-05_I16_NUL_JSONB.md`
- P0 瞬态恢复报告：`docs/TRANSIENT_FAILURE_RECOVERY_BUILD_REPORT_2026-11-05.md`
- 运行手册：`docs/PHASE_3_OPERATIONS_RUNBOOK.md`
