# 缺陷修复记录：Evidence JSONB 中的 NUL 字节导致 Worker 退出

> **日期：**2026-11-05  
> **触发场景：**Issue #16 首次真实执行  
> **严重级别：**P0（Worker 进程退出、工单卡在 running）  
> **状态：**已修复、已回归、已用真实 DeepSeek 链路验证

## 1. 概要

Issue #16 首次真实执行时，模型和沙箱均已成功返回，但 Worker 在把执行证据写入 `evidence` 表时退出：

```text
psycopg.errors.UntranslatableCharacter: unsupported Unicode escape sequence
DETAIL:  \u0000 cannot be converted to text.
CONTEXT:  JSON data, line 1: ... int, b: int) -> int:\r\n-    return a + b#\u0000...
```

Worker 退出后 Ticket 停留在 `running`，租约到期后由重启的 Worker 回收为：

```text
Ticket: blocked / EXECUTION_INTERRUPTED
Assignment: expired / LEASE_EXPIRED
```

随后通过人工重试 API 重新入队，run 2 使用修复后的代码成功完成。

## 2. 时间线（UTC）

| 时间 | 事件 |
|---|---|
| 13:52:47 | Issue #16 `opened` 事件到达，正常忽略 |
| 13:53:06 | `labeled / agent:fix` 事件到达；GitHub 授权因安装令牌过期失败 |
| 13:56 左右 | 代签发新的只读安装令牌并验证通过 |
| 13:59:13 | 通过 `retry-authorization` 重置事件，Router 重新授权成功 |
| 13:59:21 | Ticket `4bf40d31-5ef8-4419-9ab0-57f5f43e0552` 创建 |
| 13:59:22 | Worker 领取，run 1 attempt 1 开始 |
| 14:00 左右 | 模型与沙箱成功，Evidence 插入触发 NUL/JSONB 错误，Worker 退出 |
| 14:05:24 | 修复后 Worker 重启 |
| 14:05:25 | 旧租约回收：`expired / LEASE_EXPIRED`，Ticket `blocked / EXECUTION_INTERRUPTED` |
| 14:05:37 | 人工重试 API 重新入队（run 2） |
| 14:05:54 | run 2 完成：`shadow_completed / CANDIDATE_NEEDS_HUMAN_REVIEW` |

## 3. 根因

Issue #16 的 base 提交 `88e0dad58d134f28f8b972da82e8a1bcdbb3a00c` 中，`calc.py` 含有 **41 个 NUL 字节**（注释被破坏）：

```text
def add(a: int, b: int) -> int:
    return a + b#\x00 \x00h\x00a\x00r\x00m\x00l\x00e\x00s\x00s...
```

Worker 的 Evidence 明细会保存以下内容：

- `diff_excerpt`：原始文件与模型补丁的 unified diff；
- `raw_output_excerpt`：模型原始输出；
- `output_excerpt`：沙箱测试输出；
- `resource_usage.inspect`：Docker inspect 结果；
- `candidate_patch`：模型补丁。

这些字段此前没有做 NUL 清洗。PostgreSQL `jsonb` 不能存储字符串中的 `\u0000`，因此 `INSERT INTO evidence` 在提交时失败。异常属于 `SQLAlchemyError`，Worker 主循环按既有策略停止进程。

**结论：** 模型和沙箱不是故障点；故障点是“外部内容（仓库文件/模型输出/测试输出）中的 NUL”未经清洗就进入 JSONB。

## 4. 修复

`src/reporelay/worker.py` 新增递归清洗函数（`worker.py:472`）：

```python
def _json_safe(value: Any) -> Any:
    """Replace NUL characters that PostgreSQL JSONB cannot store."""
    if isinstance(value, str):
        return value.replace("\x00", "\ufffd")
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value
```

应用位置：

- `_sandbox_evidence` 的 `command`、`resource_usage`、`detail`、`candidate_patch`（`worker.py:536-558`）；
- `_failure_evidence` 的 `detail`（`worker.py:580`）。

设计选择：

- 保留证据可读性：将 NUL 替换为 `U+FFFD`，而不是丢弃整个字段；
- 哈希不变：`log_sha256` 仍基于原始输出计算，审计摘要不受清洗影响；
- 补丁内容本身仍由 `ChatCompletionsModel._parse_patch` 拒绝 NUL；本次修复是证据落库的纵深防御；
- 不做数据库迁移。

## 5. 回归测试

新增测试：

| 测试 | 位置 | 覆盖 |
|---|---|---|
| `test_json_safe_replaces_nul_in_nested_values` | `tests/unit/test_worker_classification.py:192` | 嵌套 dict/list 中的 NUL 清洗 |
| `test_evidence_sanitizes_nul_bytes_from_sandbox_output` | `tests/unit/test_worker_classification.py:207` | 沙箱输出含 NUL 时 Evidence 明细可序列化 |
| `test_nul_bytes_in_model_and_sandbox_output_are_sanitized` | `tests/integration/test_phase2_retry.py:592` | PostgreSQL JSONB 落库；模型 raw output、沙箱 output、Docker inspect 同时含 NUL |

验证结果：

```text
pytest: 325 passed, 1 warning
ruff check: 通过
ruff format --check: 通过
mypy src/reporelay: 通过
```

唯一警告为上游 Starlette `TestClient` 弃用提示。

## 6. Issue #16 真实执行验证

最终 Ticket：

```text
shadow_completed / CANDIDATE_NEEDS_HUMAN_REVIEW
run_number = 2
version = 5
base_sha = 88e0dad58d134f28f8b972da82e8a1bcdbb3a00c
```

`candidate_test` Evidence：

| 字段 | 值 |
|---|---|
| `detail.model` | `deepseek-flash` |
| `detail.model_usage.prompt_tokens` | 216 |
| `detail.model_usage.completion_tokens` | 46 |
| `detail.model_usage.total_tokens` | 262 |
| `status` / `exit_code` | `passed` / `0` |

`baseline_reproduction`：`failed_as_expected` / exit `1`（原始文件 NUL 导致 `SyntaxError: source code string cannot contain null bytes`）。

候选补丁：

```python
def add(a, b):
    return a + b


def multiply(a, b):
    return a * b
```

`create_pull_request` 操作为 `planned`，未创建 PR。

第一次运行（run 1）已调用 DeepSeek，但 Evidence 因崩溃丢失，token 用量未落库；run 2 记录到 262 tokens。

**后续处置（2026-11-05）：** 人工复核认为候选补丁与 Issue #16 的描述不匹配（base 代码没有 multiply 函数），决定不发布。由于 `shadow_completed` 不在管理 API 的可取消状态内，已执行一次带审计的受控行政取消：

```text
Ticket #16: cancelled / OPERATOR_CANCELLED, version 6
Audit: administrative_cancel / OPERATOR_CANCELLED
Active assignments: 0
PR subscription: none
Sandbox cleanup: ok
```

`create_pull_request` Operation 保持 `planned`，但发布器会因 Ticket 已取消而拒绝发布。

## 7. 补丁质量与一个仓库/Issue 不一致

Issue #16 描述为“优化现有 multiply 函数的加法循环”，但 base 提交的 `calc.py` **没有 multiply 函数**，只有带 NUL 污染的 `add`。模型因此新增了一个 `multiply(a, b): return a * b`，并移除了 `add` 的类型注解；现有测试只覆盖 `add`，因此全部通过。

结论：

- 补丁能修复实际阻塞（NUL 污染）并通过现有测试；
- 但它不是对“现有乘法循环”的重构优化；
- 若需要验证更复杂的重构能力，应先把真实的乘法循环实现和测试放入 base 分支，再创建描述与代码一致的 Issue。

## 8. 运维注意与后续

1. 本次修复只改 Worker，无需数据库迁移；修复后 Worker 已重启（PID 随重启变化）。
2. 租约中断的工单保持 `blocked / EXECUTION_INTERRUPTED`，由人工重试 API 恢复；本次 run 2 已成功。
3. 本次未触发 `TRANSIENT_RETRY_EXHAUSTED`、`TRANSIENT_RETRY_SCHEDULE_EXCEEDED` 或 `SANDBOX_OUTCOME_UNKNOWN` 告警。
4. 后续可评估：
   - 在模型调用完成后先持久化 token 用量，再执行沙箱，避免同类崩溃时费用证据丢失；
   - 对其他 JSONB 写入点（如 `Operation.result`）做同样的 NUL 清洗；
   - 评估单个任务的数据错误是否应只阻塞当前工单而不是退出整个 Worker。

## 9. 相关文件

- 修复：`src/reporelay/worker.py`
- 单元测试：`tests/unit/test_worker_classification.py`
- 集成测试：`tests/integration/test_phase2_retry.py`
- P0 报告：`docs/TRANSIENT_FAILURE_RECOVERY_BUILD_REPORT_2026-11-05.md`
- 运行手册：`docs/PHASE_3_OPERATIONS_RUNBOOK.md`
