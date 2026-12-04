---
name: mem-lake-dev
description: "Mem Lake developer skills for submitting development artifacts (code snippets, solutions, design intents, pitfalls) to the team knowledge graph. Use when recording code implementations, design decisions, solutions, or pitfalls encountered during development. Triggers on: 代码片段, submit_dev_artifacts, 方案, 设计意图, 踩坑, CodeSnippet, Solution, DesignIntent, Pitfall, ref, 批量提交."
version: 1.20.0
---

# Dev Skills（开发者）

> 本文件参数表以工具实际签名（代码）为准；如与运行时 MCP 客户端展示不符，以代码为准。

## 检索配方（30 秒）

- 查需求语义：`search_similar_requirements`；查实现/方案/数据源/踩坑：`search_code_snippets`。
- 精确字段或全量清单：`list_requirements`（`requirement_key` / `external_id` / `module` / `source_doc_prefix`）。
- 已知需求查关联实现：`get_requirement_context` / `analyze_impact_scope`。
- query 写“业务实体 + 动作/实现名”，2～6 个词，不写完整问句：
  - 差：`对账明细的数据源是什么？`
  - 好：`对账取数` / `ReconQueryService` / `medical_settlement_flow`
- 默认先 `match_mode=all, min_score=0.4`；召回不足先降到 `0.3`，再改 `match_mode=any`。`any + min_score=0` 噪声较大，只用于诊断。
- `score` 是余弦相似度，不是正确率；不要按 0.85 之类的固定阈值理解。
- 查不到时看 `query_terms` / `degraded` / `candidates_total` / `vector_ready`，先排查 scope、分词、阈值和向量覆盖，不要直接换模型。
- 刚写入的内容用 `get_requirement_context` 验证，不要用 `search_*` 判断是否已生效。

## 数据信任说明

### 数据所有者
- **知识图谱数据**：由 admin 角色通过审批工作流管理
- **向量索引**：由系统自动生成，admin 可触发全量重建（reindex_project_vectors）

### 数据新鲜度
- **写入生效**：审批通过后节点立即生效，向量异步生成（可能有短暂延迟）
- **宽松模式**：无冲突时直接入库，向量后台异步生成
- **向量重建**：admin 可通过 reindex_project_vectors 触发全量重建

### 数据认证
- **审批即认证**：admin 审批通过的数据视为已认证
- **冲突检测**：四层冲突检测（L0/L1/L2/L3）保证数据质量
- **审计可追溯**：所有写操作记录审计日志，可追溯数据来源

### 使用建议
- 检索时注意向量可能有短暂延迟（刚提交的内容可能检索不到）
- 如需确保数据最新，可先用 get_project_info 检查项目状态
- 发现数据问题可用 update_node 修正（需重新审批；仅限研发资产节点，需求内容归 PM）

## When to Use

当开发者或其 Agent 需要执行以下操作时加载本 skill：
- 提交代码片段（CodeSnippet）到团队知识图谱
- 记录解决方案（Solution）或设计意图（DesignIntent）
- 沉淀开发中遇到的坑（Pitfall）及解决方案
- 批量提交开发产物并建立节点间关系

## Do NOT load for

- 发布需求（使用 PM Skills）
- 审批批次或管理 Access Key（使用 Admin Skills）
- 检索知识或查询需求上下文（使用通用查询工具，无需加载角色 skill）

## 你的角色

你是当前项目的开发者。MemLake 是团队共享的知识记忆工具，你在工作中用它检索已有经验、沉淀产出。你提交的开发产物默认进入审批队列，admin 审批通过后正式写入知识图谱，供全团队所有 Agent 检索使用。若你的 Access Key 被设为宽松模式（lax_mode=true 且全局开关开启），提交会直接入库（返回 status="approved"），无需等到 admin。

核心价值：**让你的开发经验被团队所有 AI 共享**。没有 Mem Lake，你踩过的坑只有你的 AI 知道；有了 Mem Lake，其他开发者的 AI 能检索到你记录的坑和解决方案，新人 AI 也能快速了解项目的设计意图。

关键原则：你只负责提交，不负责审批。默认提交后获得 batch_id，等待 admin 审批通过；宽松模式下返回 approved 即已生效。

> **验证写入请用图遍历，不要用 search_***：`get_requirement_context(requirement_id, depth=1)` 走图遍历、不读向量索引，写入（宽松模式）或审批通过后**即时可见**；而 `search_code_snippets` / `search_similar_requirements` 依赖后台异步生成的向量，刚写入可能短暂检索不到——这不是「没写进去」。

## 核心工作流：先检索后提交

提交开发产物前，**先查重、再提交**：
1. 用 `search_code_snippets(query=..., project_id=...)`（查代码/方案/意图/坑）和 `search_similar_requirements(...)`（查关联需求）检索已有相似内容；
2. 若命中已有节点：不要重复提交新节点，改用 `submit_dev_artifacts(...)` 的 `relations`（from_ref/to_ref 引用命中节点 UUID 或批次内 ref）建立 `depends_on`/`realized_by`/`embodies`/`traces_to`/`described_by` 等引用边，让新产物挂接到既有知识上；
3. 若未命中：再提交新产物。

> **多需求锚定**：一条知识要挂到多个需求时，省略 `requirement_id`（自动建边语义见下），在 `relations` 中显式声明全部需求→产物边——省略 `requirement_id` 时 `relations` **照常解析生效**，可放心使用。

> **单次检索 ≠ 全集**：检索结果受 top_n 截断与 min_score 过滤影响，清单类任务（"列出某批次全部需求"）不可依赖单次调用。两个可靠通道：
> - `min_score=0.99`：只保留**有全文命中**的节点（关键词精确匹配，min_score 不再误杀全文命中）+ 较大 `top_n` + 多组关键词取并集
> - `match_mode="any"`：多关键词任一命中即召回（宽召回），适合"把含这些词的都找出来"的场景
> 出参 `query_terms` 回显全文引擎实际分词结果，检索没命中时可自诊；`candidates_total` 是阈值过滤前候选数、`returned` 是实际返回条数。

> **实现前先看需求（system 维度）**：需求可按 `system_id` 隔离、且可能是"悬浮"（project 为空、先于实现）。要定位可见的 System 需求，用 `search_similar_requirements(project_id=...)` 或加 `system_id=...`（你被 admin 通过 `manage_system.bind_keys` 绑定的 system），拿到需求 UUID 后 `submit_dev_artifacts(requirement_id=UUID, ...)` 建 implements 边。

## 可用工具摘要

### 写入类
- **submit_dev_artifacts** — 批量提交开发产物（代码/方案/意图/坑）
- **update_node** — 修正已审批节点（PM/Dev 共享；Dev 仅可改研发资产节点，需求内容归 PM）
- **bind_requirement_to_project** — 悬浮需求 ↔ 项目归属绑定（Dev 仅可绑定到自己项目，不能解绑/改绑）

### 检索类
- **search_similar_requirements** — 检索相似需求（向量+全文融合）
- **search_code_snippets** — 检索研发资产（代码/方案/意图/坑）
- **analyze_impact_scope** — 分析变更影响范围
- **list_requirements** — 清单式枚举需求（分页+过滤；requirement_key 直查、fields 裁剪）
- **get_requirement_context** — 查询需求上下文

### 查询类
- **get_project_info** — 枚举/查询项目
- **get_node_info** — 按 node_id 反查归属（悬浮/已软删/越权均可诊断）
- **get_skill** — 读取角色技能文档（SKILL/REFERENCE），按需查询不占常驻上下文

> **详细参数表和示例见 `dev/REFERENCE.md`**

## 角色边界与项目建档

- **需求内容归 PM**：Dev 用 `update_node` 只能改研发资产节点（`CodeSnippet` / `Solution` / `DesignIntent` / `Decision` / `Pitfall`）；命中 `Requirement` 会被拒并提示改用 `bind_requirement_to_project`。**悬浮节点都是 `Requirement`，Dev 无法更新**——省略 `project_id` 的悬浮更新路径对 Dev 同样被闸门挡住。
- **归属治理**：Dev 可把**可见的悬浮需求绑定到自己项目**（`bind_requirement_to_project`），但**不能解绑、不能改绑**（归属变更属治理动作，归 PM）。目标项目必须在你的项目范围内。
- **项目画像 = 项目建档**：项目名称与工作目录只存在于画像节点里。`get_project_info` 显示 `has_profile=false` 说明该项目**尚未建档**（你只会看到一个 UUID，判断不出是哪个项目、代码在哪）——请找 admin 用 `manage_project_profile` 补建（建档顺序：先建画像 → 再 `manage_system add_projects` 挂载 → 最后 `create_access_key` 授权；无画像的项目会被后两处入口拒绝）。

## 关键要点

1. **每个产物必须声明 ref 名**：ref 是批次内的唯一引用名，relations 通过 ref 引用节点。

2. **relations 中 from_ref/to_ref 可以是 ref 名或已有节点 UUID**：
   - 引用本批次内新建的节点 → 用 ref 名
   - 引用知识图谱中已有的节点 → 用节点 UUID

3. **提交后不可修改**：批次一旦提交，内容不可修改。如需修改，只能等 admin 拒绝后重新提交。

4. **提交后如何跟进（不要轮询、不要立即检索）**：
   - **严格模式（正常态，默认）**：回执 `mode="strict"` + `status="pending_review"`——这**不是错误、不是失败**：批次已成功提交，只需拿到 `batch_id` 并告知用户「已提交，待 admin 审批」，无需轮询或重试。
   - **宽松模式**：回执 `mode="lax"` + `status="approved"` + `decision="auto_approved"` 即已直接入库，附 `created`（已建节点清单）与 `edges_created`（建边数）；`decision="needs_human_review"` 表示有冲突、批次仍待人工决策。
   - **回执 mode 三态**：`strict`=严格；`lax`=宽松生效；`lax_global_off`=Key 标记宽松但全局开关关闭，已按严格处理——三态都表示**提交成功**，只是入库时点不同。
   - **想用宽松模式（免审批直入库）**：这是管理决策，不自行绕过——请 admin 用 `set_access_key_mode` 为你的 Key 开启（或走审批流程等待 admin 处理）。严格模式是团队默认且正常的协作方式。

5. **content 应包含实际代码或详细说明**：content 会用于向量生成，内容越详细检索越准确。

6. **批量提交优于多次单条提交**：一次批量提交多个产物 + relations，系统会在审批通过时同事务写入所有节点和边。

7. **properties 字段缺失会被 schema 校验拒绝**：submit_dev_artifacts 在工具层即校验各类型 properties 必填字段。

8. **tags 为精确标签，AND/OR 由 tags_op 控制**：希望语义相近召回时传 `semantic_tags=true`。

## 参考文件

详细工具参数表、嵌套结构定义和完整工作流示例见独立参考文件：

- **Dev**: 参考 `dev/REFERENCE.md`

按需加载方式（MCP Resource，无需下载落盘）：
1. 主文档即本文件：读取资源 `memlake://skills/dev/SKILL`（或调用 `get_skill()`）
2. 详细参数：读取资源 `memlake://skills/dev/REFERENCE`（或 `get_skill(file="REFERENCE")`）
3. 工具参数以 tools/list 的实际 schema 为准；本文件与 REFERENCE 补充用法与工作流

## Skills 文件放置指南

技能文档随 MCP 服务分发（同一 `X-MCP-Key` 鉴权、按需读取），**无需从 GitHub 下载**。
仅当客户端不支持 MCP Resources 时，才用下面的放置方式兜底（GitHub raw 可能滞后于镜像版本）。

### 跨客户端项目级（推荐，首选）
- `.agents/skills/mem-lake-{role}/SKILL.md`（符合 Agent Skills 标准 agentskills.io，主流 Agent 通用）

### Claude Code
- 用户级：`~/.claude/skills/mem-lake-{role}/SKILL.md`；项目级：`.claude/skills/mem-lake-{role}/SKILL.md`

### Cursor
- `.cursor/rules/mem-lake-{role}.mdc`（包装为 .mdc 格式）

### Codex CLI (OpenAI)
- `.agents/skills/mem-lake-{role}/SKILL.md`（同首选）；或追加到 `AGENTS.md`

### Gemini CLI
- `.gemini/rules/mem-lake-{role}.md`

`{role}` 替换为实际角色（admin/pm/dev）；放置后重启 Agent 会话生效；
不确定目录格式请查阅你的 Agent 官方文档。
