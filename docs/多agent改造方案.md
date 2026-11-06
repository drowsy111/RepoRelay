# 多 Agent 改造方案（评估稿）

> **状态：**方案评估；模型后端迁移已完成，多 Agent 代码尚未开始。  
> **日期：**2026-11-05  
> **范围：**将 RepoRelay 当前的单 Agent 固定流水线 Worker，改造为 DeepSeek Superagent 式 L2 有界多 Agent 协作模式。  
> **依据：**当前项目代码、`docs/PROJECT_DEVELOPMENT.md`、阶段二/阶段三验收与构建报告。

## 0. 当前进度

| 项目 | 状态 |
|---|---|
| 单 Agent 固定流水线 | 已实现并用于真实 PR 验收 |
| 模型后端 | 已从本地 LM Studio 切换为 DeepSeek `deepseek-flash`，保留 `lmstudio` 回退 |
| DeepSeek 真实推理 | 待配置受限 API Key 后执行 smoke test |
| 多 Agent 编排 | 未开始 |
| 多 Agent 黄金评测集 | 未开始 |

### 0.1 模型后端更新（2026-11-05）

- `model.py` 的 `LMStudioModel` 已泛化为 `ChatCompletionsModel`，同时支持无认证的本地 LM Studio 和 Bearer 认证的 DeepSeek API。
- 当前执行策略指向 `https://api.deepseek.com/v1`、模型 `deepseek-flash`、`timeout=120s`、`max_tokens=4096`；原 LM Studio 策略备份为 `phase2-execution-policy.lmstudio.json`。
- DeepSeek 后端会关闭 thinking，以获得稳定的结构化 JSON 补丁；模型 token 用量写入候选测试 Evidence。
- `deepseek` 后端要求受限 API Key 文件和 `REPORELAY_MODEL_REMOTE_ATTESTED=true`；Issue 正文和按策略选中的仓库文件会发送到 DeepSeek，数据边界已在 README 和阶段二评估中记录。
- 切换后全量测试 **288 项通过**，Ruff 和 mypy 通过；尚未使用真实 Key 发起推理。
- 这次变更降低的是“3B 本地模型做 Planner/Reviewer”的能力风险，**不减少**多 Agent 编排、评测、沙箱和运维的工作量。

## 1. 背景与目标

当前 RepoRelay 的 Worker 是单 Agent 固定流水线：领取 Assignment 后，依次完成授权复核、固定 commit 快照、单次模型补丁、云端沙箱基线/候选测试和证据落库。它不是多 Agent 协作模式；多个 Worker 实例只是并发领取不同工单，同一工单只由一个租约持有者处理。

改造目标不是做开放式的 Agent 集群，而是：

- 让 Worker 能处理更复杂、模糊、多文件、需要多轮验证的研发工单；
- 把“一次性生成”变成“有预算、可验证、可回放的闭环”；
- 保持确定性编排、安全边界、审计能力和人工最终审查；
- 保留单 Agent 固定流水线作为简单任务的快速路径。

## 2. 当前 Worker 基线

### 2.1 已实现能力

- `worker.process_once()` 每次领取一个 Assignment，执行固定流水线。
- `worker.py:729` 的真实执行链路：
  - 授权复核；
  - 拉取固定 commit 快照；
  - 单次 `ChatCompletionsModel.propose_patch()`，后端可为本地 LM Studio 或 DeepSeek API；
  - 云端沙箱执行 baseline/candidate 测试；
  - 落库 Evidence，包含模型名和 token 用量；
  - 生成 `create_pull_request` 拟动作或阻塞交人工。
- `worker.py:79` 使用 PostgreSQL `FOR UPDATE SKIP LOCKED` 领取任务。
- 已有租约、心跳、递增令牌、过期回收、有界重试、人工重试。
- 已有 Ticket 状态机、Evidence、Operation、Subscription、Audit。
- 已有发布门槛与独立发布器；发布器不自动合并。
- 当前 Worker 约 962 行；全量测试 288 项通过；数据库 13 张表、10 个迁移。
- 沙箱客户端 `remote_sandbox.py:46` 是单次 `/execute` 协议，一次返回 baseline/candidate 结果。

### 2.2 当前缺口

- 没有 Agent 抽象、Agent 间消息协议、共享产物存储。
- 没有“计划—执行—验证—修正”多轮循环。
- 没有工具注册表与按 Agent 的工具权限。
- 没有按 Agent 的模型、token、费用、超时预算；跨任务费用预算和价格告警仍未实现。
- 没有 step 级 trace、重放和 Agent 质量评测。
- 沙箱不支持多轮工作区操作。
- 没有 Watchdog/人工升级策略。
- 没有多 Agent 黄金评测集。
- 远程模型数据外发边界已显式化，但多 Agent 会把更多上下文和中间产物发送给模型，需要按角色限制输入。

## 3. 多 Agent 层级定义

| 层级 | 形态 | 说明 | 可行性 |
|---|---|---|---|
| L0 单 Agent 固定流水线 | 当前实现 | 固定步骤，单次模型补丁，任务级重试 | 已实现 |
| L1 多角色串行 | Planner → Coder → Verifier | 确定性编排，结构化产物交接，不自由对话 | 高 |
| L2 Superagent 式有界自治 | Coordinator/Main Session + 按需创建、可并行的 Execution Session；Explorer、Coder、Verifier、Reviewer 是可组合能力，不是固定串行链 | 主会话维护上下文、按事件/依赖分派执行会话，带最大轮次和预算 | 中高 |
| L3 开放自治集群 | Agent 自由协商、动态组队、长期记忆 | 研究性强，难测试、难审计、成本不可控 | 低，不建议 |

本项目建议目标定在 **L2**，不采用 L3。

> **概念澄清：**DeepSeek Superagent 的核心不是 `Planner → Coder → Verifier → Reviewer` 这种固定多角色串行。按项目文档的归纳，它更接近 Router/Coordinator 接收事件、主会话维护任务上下文、按需创建或分派执行会话（Worker），执行会话可以并行、可以独立恢复，只在需要决策或验收时打扰人。公开原型是研究原型，设计文章与公开代码可能存在差异；本项目借鉴的是这种“主会话 + 执行会话”的协作方式，而不是固定角色链。

## 4. 为什么从单 Agent 固定流水线改为 L2

### 4.1 单 Agent 固定流水线的上限

当前 `worker.py:729` 的执行链路是：

```text
授权复核 → 拉快照 → 单次模型补丁 → 沙箱跑基线/候选测试 → 写证据
```

问题不是“只有一个模型”，而是**流程不可变、上下文一次性、失败不可在任务内修正**：

1. **不能重规划**：基线没有复现、候选测试失败时，`_interpret_sandbox_result()` 直接落到 `not_reproduced` / `candidate_test_failed`，不会根据失败原因换一种修复策略。
2. **不能多轮探索**：`_assemble_files()` 一次性选文件塞给模型，模型不能主动“再看一个文件”“跑一个定向测试”“根据报错再改一版”。
3. **单次调用承担多种认知任务**：理解 Issue、定位代码、生成补丁、理解测试失败、判断风险，全在一个 prompt 里，上下文容易被稀释。
4. **缺少独立审查**：测试通过不等于补丁正确或安全，当前没有 Critic/Reviewer 角色做独立复核。
5. **失败归因粗**：最终只有一个 Ticket 状态和证据，无法区分是规划错、定位错、补丁错还是测试环境问题。
6. **任务内无并行**：探索、测试、审查只能串行，长任务延迟高。
7. **模型后端切换只改变了单次生成能力**：DeepSeek `deepseek-flash` 比本地 3B 更强，但固定流水线仍然只调用一次、不会根据失败重规划；能力提升不会自动变成多 Agent 闭环。

这些问题在简单任务上不明显，但一旦工单变成“多文件、需求有歧义、测试需要多轮调整”，固定流水线就会频繁把本可在任务内解决的问题推给人工。

### 4.2 L2 的收益

L2 不是“多角色按固定顺序串行”，也不是让 Agent 自由发挥，而是**把固定流程换成“Coordinator/Main Session + 可并行 Execution Session”的有预算、有边界、可审计协作**：

1. **Coordinator/Main Session 负责任务分解与分派**：维护工单上下文，根据 Issue、仓库结构和历史证据生成计划，决定启动哪些执行会话、哪些步骤可并行、何时请求人工。
2. **Explorer 负责按需取上下文**：只读取当前步骤需要的文件和测试结果，避免一次性塞满上下文。
3. **Coder 负责补丁，Verifier 负责验证**：测试失败后，Verifier 把结构化失败原因交回编排器，Coder 可以在有限轮次内重试，而不是整单直接失败。
4. **Reviewer 做独立审查**：检查补丁是否越界、是否只修改允许路径、测试证据是否充分，降低“测试通过但改错了”的风险。
5. **编排器保留确定性控制**：最大轮次、token/费用预算、超时、工具白名单、状态转换都由程序控制，LLM 不能绕过发布门槛。
6. **只在需要时打扰人**：预算耗尽、证据冲突、需求与测试矛盾、权限变化时才升级人工，符合 Superagent“减少人的注意力成本”的核心目标。
7. **失败可归因、可回放**：每个 AgentStep、Artifact、ToolCall 都落库，能看出是哪一步、哪一轮、哪个证据导致失败。
8. **角色是能力，不是固定链路**：Explorer、Coder、Verifier、Reviewer 可以由 Coordinator 按需调用、并行启动或跳过；串行只是最简单的一种调度方式。

### 4.3 为什么是 L2，不是 L3

L3 的问题：

- 轮次、成本和时延不可控；
- Agent 间自由对话难以复现和测试；
- 权限边界容易被 prompt injection 突破；
- 出错后很难判断责任链；
- 对本项目这种“单仓库、单工单、强审计”场景收益不成比例。

L2 保留了**确定性编排、最大轮次、预算、人工升级和发布器独立把关**，拿到多 Agent 的大部分收益，同时不牺牲现有安全模型。

### 4.4 为什么不建议无脑替换

更合理的做法是**混合路由**：

- 简单、明确、单文件的工单 → 继续走单 Agent 固定流水线，快、便宜、稳定；
- 复杂、模糊、多文件、测试失败需要多轮修正的工单 → 升级到 L2；
- L2 失败或超预算 → 回退到单 Agent 结果或直接阻塞交人工，而不是无限重试。

一句话：**继续用单 Agent 固定流水线，适合“已知路径的正确执行”；改用 L2，是为了处理“路径本身不确定”的研发工单。**

## 5. 目标架构

保留现有确定性外壳，把 Worker 改造成 Agent Runtime：

```text
Assignment / Lease（不变）
        ↓
Coordinator / Main Session（新增，持有租约，维护工单上下文）
        ├─ Execution Session: Explorer（只读）
        ├─ Execution Session: Coder（补丁）
        ├─ Execution Session: Verifier（测试）
        └─ Execution Session: Reviewer（审查）
        ↓
AgentRun / AgentStep / Artifact / ToolCall（新增持久化）
        ↓
Evidence + Publisher Gate（保留）
```

执行会话不必全部串行：无依赖的步骤可并行，有依赖的步骤等待上游 artifact；Coordinator 决定调度顺序，而不是硬编码角色链。

关键设计：

1. **外层仍由一个 Worker 持有 Assignment 租约**，内部 Agent 作为 step 运行。不要让每个子 Agent 独立领取数据库 Assignment，否则要引入子租约、fencing token 和更复杂的恢复逻辑。
2. **Agent 间不直接自由聊天**，通过数据库中的 typed message / artifact 交接，例如 `PlanArtifact`、`PatchArtifact`、`TestEvidence`、`ReviewVerdict`。这样可审计、可重放、可测试。
3. **编排器是确定性的状态机**，LLM 只负责内容生成和判断建议，不能直接决定权限或跳过发布门槛。
4. **工具按角色授权**：Explorer 只读快照；Coder 只能提交补丁；Verifier 只能调用沙箱；Reviewer 只读证据；任何 Agent 都不持有 GitHub 写令牌。
5. **发布器保持独立**，继续做最终证据、路径、补丁范围和幂等检查，不把写权限交给 Agent。
6. **增加 feature flag**，例如 `WORKER_MODE=single|multi_agent`，保留单 Agent 回退路径。
7. **MVP 先用一次性沙箱**；若要做多轮“读文件—改代码—跑测试—再改”，需要扩展云端沙箱为工作区会话协议，这属于额外工程量。
8. **模型后端统一抽象**：Coordinator 和各角色统一走 `ChatCompletionsModel`；DeepSeek `deepseek-flash` 为当前默认，LM Studio 为离线/降级回退；每次角色调用记录模型名、token、耗时和费用估算，禁止角色自行切换端点或读取凭据。

### 5.1 推荐角色

| 角色/能力 | 职责 | 权限 |
|---|---|---|
| Coordinator / Main Session | 接收 Assignment、维护任务上下文、按事件/依赖创建和分派执行会话、控制预算/轮次/升级 | 不直接改代码、不碰 GitHub 写接口 |
| Planner（能力） | 理解 Issue、选择文件、制定步骤、决定是否升级人工 | 只读任务与证据 |
| Explorer | 读取快照文件、定位相关代码与测试、输出事实与引用 | 只读快照 |
| Coder | 生成结构化补丁、解释修改理由 | 只能提出补丁，不能发布 |
| Verifier | 调用沙箱执行基线/候选测试，解释失败原因 | 只能调用沙箱 |
| Reviewer | 复核补丁范围、测试证据、风险和是否需要返工 | 只读证据与补丁 |

### 5.2 数据模型建议

新增或扩展：

- `agent_run`：一次 Agent 编排运行，关联 Ticket/Assignment；
- `agent_step`：一次角色执行，记录角色、轮次、输入/输出摘要、状态、耗时；
- `agent_message`：结构化的角色间消息，不存自由文本聊天记录；
- `artifact`：计划、补丁、测试证据、审查结论等，含 SHA-256 和引用关系；
- `tool_call`：工具名、参数摘要、结果摘要、耗时、错误；
- `model_call`：模型、token、费用、延迟、角色；单 Agent 阶段已把 token 用量写入候选测试 Evidence，多 Agent 阶段需要独立的 `model_call` 聚合和跨任务预算；
- 现有 `Evidence`、`Operation`、`Audit` 继续作为最终交付与审计依据。

### 5.3 编排状态

建议采用有界状态机：

```text
queued
  → coordinating（主会话建立/恢复上下文与计划）
  → dispatching（按依赖并行或串行启动执行会话）
      ├─ explore
      ├─ patch
      ├─ verify
      └─ review
  → integrating（汇总 artifact/证据，判断是否返工）
  → (replan / repatch / verify)  [有限轮次]
  → shadow_completed / blocked / failed
```

约束：

- 最大轮次可配置，例如 3 轮；
- 每轮有 token、费用、时长上限；
- 超过预算直接阻塞并交人工；
- 任何角色不能直接写 GitHub；
- 最终仍由 Publisher Gate 检查证据后才能创建 PR；
- 租约过期时整轮重跑，MVP 不做复杂断点续跑；
- 执行会话可由 Coordinator 按需创建；同一轮内可并行，跨轮有依赖时串行。

### 5.4 模型路由与预算（DeepSeek 接入后）

- Coordinator、Planner、Coder、Reviewer 默认使用 `deepseek-flash`；Explorer 和 Verifier 尽量使用确定性工具，不调用模型。
- 本地 LM Studio 作为降级后端，仅在操作者显式切换时使用；同一任务内不要自动切换模型，避免证据和复现条件不一致。
- 每次角色调用记录模型名、prompt/completion tokens、耗时、估算费用和预算余量；超预算阻塞交人工。
- 远程模型返回 401/429/5xx、超时或非法 JSON 时，明确阻塞或按策略有限重试，不得把无证据的结果当作成功。
- 发送给远程模型的上下文按角色最小化：Explorer 只发文件片段，Coder 只发相关代码和计划，Reviewer 只发补丁、测试证据和需求摘要。

## 6. 工作量估算

### 6.1 分项估算（L2 目标）

| 工作包 | 内容 | 人天 |
|---|---|---:|
| 设计与协议 | ADR、角色边界、消息/产物 schema、评估口径 | 3–5 |
| 数据模型与迁移 | `agent_run`、`agent_step`、`agent_message`、`artifact`、`tool_call`、`model_call` | 3–5 |
| Worker 编排器 | AgentRuntime、有界循环、状态机集成、取消、恢复 | 5–8 |
| Agent 实现 | Planner、Explorer、Coder、Verifier、Reviewer 的提示词、结构化输出、校验 | 6–10 |
| 工具与权限 | 工具注册、参数校验、路径/命令/网络白名单、读写分离 | 4–6 |
| 上下文与产物 | 文件选择、快照摘要、上下文压缩、artifact 引用、幂等 | 3–5 |
| 沙箱扩展 | 多轮工作区或多次工具调用；若维持一次性测试则显著减少 | 3–8 |
| 可靠性与可观测 | step trace、token/费用、超时、取消、失败恢复、人工升级 | 4–7 |
| 远程模型成本与限流 | 按角色/轮次记录 token、费用估算、速率限制、预算与告警 | 2–4 |
| 测试与评估 | 单测/集成/故障注入、golden set、单 Agent 对比、回归 | 6–10 |
| 文档与灰度 | 配置、运行手册、开关、回滚、演示 | 2–4 |
| **合计** |  | **41–72 人天** |

### 6.2 三档估算

| 方案 | 范围 | 工作量 | 周期（1 人） |
|---|---|---:|---:|
| 多角色串行 MVP | Planner → Coder → Verifier，确定性编排，一次性沙箱 | 15–25 人天 | 3–5 周 |
| Superagent 式 L2 | Coordinator + 主会话/执行会话、并行分派、有限修正循环、人工升级、trace、评测、远程模型成本控制 | 42–69 人天 | 9–14 周 |
| 接近生产可用 | 沙箱工作区、安全红队、成本/运维、完整评测 | 67–104 人天 | 14–21 周 |

> 假设：1 名熟悉代码的工程师；不包含长期运维、数据标注和模型采购流程；如果模型能力不足或沙箱协议需要重写，工期取上限。DeepSeek API 的单价、限流和可用性会影响实际工期；本估算不包含企业采购和合规审批。

## 7. 可行性评估

| 维度 | 判断 | 说明 |
|---|---|---|
| 技术可行性 | 高（L1）/ 中高（L2） | 现有队列、租约、证据、发布门槛可直接复用 |
| 进度可控性 | 中 | 编排器和数据模型可控，模型行为不可控 |
| 模型能力 | 中高 | 已切换 DeepSeek `deepseek-flash`，能力显著强于本地 3B；仍需用 golden set 验证 Planner/Reviewer 的结构化输出与审查质量 |
| 安全可行性 | 中高 | 工具白名单、沙箱隔离、发布器独立仍然有效；但远程模型会让更多 Issue、代码和中间产物离开本地，必须按角色最小化上下文并固定端点 |
| 评测可行性 | 低—中 | 当前没有多 Agent 黄金集，必须先建立任务集和判定标准 |
| 成本可控性 | 中低 | 单次调用有界，但多 Agent 会放大调用次数；跨任务 token/费用预算和价格告警仍未实现 |
| 产品收益 | 不确定 | 当前任务是“单文件修 bug + 跑测试”，多 Agent 不一定优于单 Agent 工具循环 |
| 维护成本 | 中高 | Agent 数量、消息、预算、限流、重试和观测都会增加复杂度 |

**关键结论：** 多 Agent 不是免费收益。只有当工单分布确实包含模糊、多文件、多轮调试时，L2 才划算；否则单 Agent 固定流水线更可靠。

## 8. 主要风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| LLM 非确定性 | 同一工单结果不稳定、难复现 | 确定性编排、结构化输出、最大轮次、固定温度、单 Agent 回退 |
| 模型能力不足 | Planner 计划空泛、Reviewer 误判 | 先做 10–20 个真实任务能力 spike；按角色路由不同模型；保留本地 LM Studio 回退 |
| 远程模型数据外发 | Issue、仓库文件和中间产物发送到第三方 | 仅限操作者自有的演示仓库；固定 `https://api.deepseek.com`；显式 attestation；按角色最小化上下文；敏感仓库改用本地模型 |
| API 限流或不可用 | 任务失败、延迟增加或结果不完整 | 有界超时、指数退避、明确阻塞或回退；不把远程模型失败伪报为成功 |
| 租约与状态不一致 | 子 Agent 提交旧结果、重复执行 | 一个工单一个外层租约；orchestrator 独占提交；重启则整轮重跑 |
| 沙箱协议不匹配 | 无法多轮读文件/跑测试 | MVP 保持一次性 baseline/candidate；后续扩展工作区会话 |
| Prompt Injection | Agent 被 Issue/仓库内容诱导越权 | 工具级权限、路径/命令白名单、输出校验、沙箱无凭据；远程模型不能接触 GitHub 写令牌 |
| 成本和延迟上升 | 多轮调用导致费用和耗时不可控 | 每工单 token/调用/时长预算，超限阻塞并交人工；记录每次角色调用的 token 和费用估算 |
| 过度设计 | 多 Agent 没有带来交付率提升 | A/B 对比单 Agent；设定 go/no-go 门槛 |
| 评测缺失 | 无法证明改造有效 | 建立 golden tasks、人工验收、测试通过率、成本/时延指标 |

## 9. 实施路径

0. **第 0 阶段前置（半天）**：配置受限 DeepSeek API Key，跑一次真实 `deepseek-flash` smoke test，确认 JSON 补丁能通过现有解析器和沙箱链路；失败则先修复模型接入，不进入多 Agent 开发。
1. **第 0 阶段（约 1 周）**：模型能力 spike。用 10–20 个真实 Issue 验证 Planner/Reviewer 是否能稳定输出结构化计划与审查结论；确定 L1/L2 范围和评估指标。
2. **第 1 阶段（2–3 周）**：实现确定性编排器 + Planner/Coder/Verifier 三角色 + artifact 持久化 + feature flag；保留现有发布器。
3. **第 2 阶段（3–5 周）**：增加 Explorer/Reviewer、有限修正循环、step trace、按角色 token/费用预算、人工升级；建立 golden set 并与单 Agent 对比。
4. **第 3 阶段（3–6 周）**：沙箱工作区能力、安全红队、故障恢复、限流与运维和灰度；达到生产可用标准。
5. **Go/No-Go 门槛**：如果多 Agent 在交付成功率、人工返工率、成本或时延上没有明显优势，应保留单 Agent 固定流水线，不要为了“多 Agent”而多 Agent。

### 9.1 评估指标

- 有效交付率：人工确认满足需求的任务数 / 已授权并进入执行的任务数；
- 候选测试通过率与基线复现率；
- 人工审查接受率、返工率；
- 单任务模型调用次数、token、费用、端到端时延；
- 远程模型调用成功率、限流/超时率、每次任务发送的上下文字节数和文件数；
- Agent 轮次、重试次数、预算耗尽率；
- 失败归因分布：规划、定位、补丁、测试、环境、权限、模型服务；
- 安全指标：越权写入、路径穿越、prompt injection、沙箱逃逸尝试、远程模型端点越界；
- 恢复指标：租约过期、进程中断、重复执行、旧结果提交。

## 10. 对简历/对外表述的建议

- 当前代码尚未实现多 Agent，**不要写“已实现多 Agent 协作”**。
- 可以写“**设计 Router–Worker + Coordinator/Execution Session 多 Agent 协作模式**”，作为目标架构和设计方向；不要写成固定的多角色串行链。
- 可以写“**完成可配置模型后端迁移：本地 LM Studio → DeepSeek `deepseek-flash`，包含受限凭据、端点固定、thinking 控制和 token 取证**”；这是已落地的工程工作，但不要把它混同为多 Agent。
- 完成 L2 并拿到评测证据后，再改为“**实现多 Agent 有界自治协作**”，并附上角色、编排、预算、人工升级和评测结果。
- 面试中应能解释：为什么不是 L3、Agent 间如何交接、如何防 prompt injection、远程模型的数据外发边界、租约和恢复如何处理、发布权限如何隔离。

## 11. 结论

**技术上可行，但不是一个小重构。** 当前 RepoRelay 的队列、租约、证据、沙箱和发布门槛是很好的基础，模型后端也已从本地 3B 升级为 DeepSeek `deepseek-flash`；主要工作量在 Agent Runtime、数据模型、工具权限、上下文/产物、评测、远程模型成本和运维。

推荐路径：

- 先完成 DeepSeek Key 配置和单次 smoke test；
- 再用 1 周做模型能力验证；
- 如果通过，再做 3–5 周的三角色串行 MVP；
- 验证有收益后，再扩展到 L2 有界自治；
- **注意：三角色串行只是 L1 过渡验证，不等同于 Superagent；L2 应实现 Coordinator/Main Session + 执行会话的按需分派与并行协作；**
- 始终保留单 Agent 固定流水线作为简单任务的快速路径；
- 不采用 L3 开放式自治。

---

## 附录：关键决策记录

- **2026-11-05**：确认当前 Worker 不是多 Agent 协作，而是单 Agent 固定流水线 + 多 Worker 实例并行。
- **2026-11-05**：确认下一步目标为 DeepSeek Superagent 式 L2 有界多 Agent 协作，而非 L3 开放自治。
- **2026-11-05**：修正对 Superagent 的理解：其核心不是多角色串行，而是 Router/Coordinator + 主会话/执行会话的按需分派与并行协作；L1 串行 MVP 只是过渡验证。
- **2026-11-05**：确认简历暂用“设计 Router–Worker + Coordinator/Execution Session 多 Agent 协作模式”的表述，待代码落地后再改为“已实现”。
- **2026-11-05**：模型后端从本地 LM Studio `qwen2.5-coder-3b-instruct` 切换为 DeepSeek API `deepseek-flash`，保留 `lmstudio` 作为回退后端；`deepseek` 需受限 Key 文件和 `REPORELAY_MODEL_REMOTE_ATTESTED=true`，Issue 与选中文件会外发，证据记录 token 用量。代码与配置已完成，待真实 Key 和 smoke test；切换后全量测试 288 项通过。
- **2026-11-05**：本方案的多 Agent 部分仍仅评估，未修改多 Agent 代码；模型后端迁移已单独完成。
