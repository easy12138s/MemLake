---
name: mem-lake-pm
description: "Mem Lake PM：需求检索、发布、版本关系与归属治理。Triggers: 需求, PRD, publish_requirement, 需求关系, 悬浮需求, 数据源, 影响分析."
version: 1.20.0
---

# PM Skills（产品经理）

> 工具名、参数、类型和默认值以运行时 `tools/list` 为唯一签名来源。本文件只讲任务路径；复杂 payload 再读 PM REFERENCE。

## 先定位 scope

上下文没有 UUID 时不要猜：先 `get_project_info(action="list", include_scope_meta=true, include_system_meta=true)`。没有可见 system 或需要悬浮/跨项目访问时，请 admin 核对 Key 的 `system_scope`。

## 检索任务卡

- 需求语义：`search_similar_requirements`；实现/方案/数据源/踩坑：`search_code_snippets`。
- 精确字段或全量清单：`list_requirements`（`requirement_key` / `external_id` / `module` / `source_doc_prefix`）。
- 已知需求查关联实现：`get_requirement_context`；变更影响面：`analyze_impact_scope`。
- query 写“业务实体 + 动作/实现名”，例如 `对账取数`，不要写完整问句。
- 先 `match_mode=all`；召回不足先降 `min_score`，再改 `any`。`any + min_score=0` 仅用于诊断。
- `score` 不是正确率：向量命中时通常为余弦分，纯全文命中可能是 RRF 分，不能统一套固定阈值。
- 空结果先看 `query_terms/degraded/candidates_total`；`vector_ready` 只在有结果项时可用。
- 大结果用 `fields` 裁剪；需求全集始终用 `list_requirements`，不要用多组语义搜索拼全集。

## 发布前的三个互斥分支

1. **同一需求只需补充或纠错**：不新建，使用 `update_node`。
2. **确实是新版本**：发布新需求，并在同一次 `publish_requirement(related={"supersedes":[旧UUID]})` 中声明；不要引用尚不存在的新 UUID。
3. **两个既有需求只补关系**：使用 `update_requirement_relations`。

单条需求可先 `search_similar_requirements` 查重再发布。批量需求直接 `validate_requirements → publish_requirements`；validate 已含字段、引用、批内查重和冲突预览，不必再重复搜索。

## 提交后怎么判断状态

- `pending_review`：提交成功，等待 admin；不要轮询、不要立即检索、不要重提。
- 审批中的批次不可修改；需要变更时请 admin 先 reject，再用新内容重新发布。
- `approved + decision=auto_approved`：宽松模式已入库，直接使用 `created[].node_id`。
- `needs_human_review`：仍有冲突，等待人类决策。
- `affected` 是拟变更清单；只有 `status=approved` 才表示绑定/解绑已生效。

严格模式审批后若没有节点 ID：发布时写稳定的 `external_id` 或 `source_doc`，确认 approved 后用 `list_requirements` 精确找回，再 `get_requirement_context(depth=1)`。不要靠语义搜索判断是否生效。

## 可用工具摘要

### 需求写入
- **publish_requirement** — 单条发布，可在 related 中声明旧需求关系
- **publish_requirements** — 批量发布，同一 submission 逐条对账
- **validate_requirements** — 发布前 dry-run，不写库
- **update_requirement_relations** — 两个既有需求之间补边
- **update_node** — 修正已审批节点；留空 project_id = 更新悬浮需求
- **update_requirements** — 批量标签与属性治理
- **bind_requirement_to_project** — 悬浮需求归属绑定/解绑/改绑

### 检索与对账
- **search_similar_requirements** — 需求语义检索
- **search_code_snippets** — 研发资产、实现与数据源检索
- **analyze_impact_scope** — 变更影响面
- **list_requirements** — 精确查询与分页清单，支持 fields 裁剪
- **get_requirement_context** — 需求关联上下文
- **check_requirement_conflicts** — 既有需求冲突排查
- **get_project_info** — 项目、画像与可见 scope
- **get_node_info** — 按节点 ID 反查归属和状态
- **get_submission** — submission 状态与审批时间线
- **get_requirement_graph** — 需求关系图校验
- **get_skill** — 按需读取本角色 SKILL/REFERENCE

## 角色边界

- 需求内容归 PM；研发产物由 Dev 提交，PM 只读检索。
- PM 可执行归属绑定/解绑/改绑；Dev 仅能绑定到自己项目。
- `ProjectProfile` 由 admin 维护；项目画像、system 挂载和 Key 授权不是 PM 的写入口。

## Skills 文件放置指南

优先读取 `memlake://skills/pm/SKILL`（或 `get_skill`），复杂 payload 再读 `memlake://skills/pm/REFERENCE`。仅客户端不支持 MCP Resources 时，将本文件放到 `.agents/skills/mem-lake-pm/SKILL.md` 并重启会话；无需从 GitHub 下载。
