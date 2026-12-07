---
name: mem-lake-dev
description: "Mem Lake Dev：需求与研发资产检索、代码/方案/意图/踩坑提交及关系挂接。Triggers: 代码片段, 方案, 设计意图, 踩坑, 数据源, submit_dev_artifacts."
version: 1.20.0
---

# Dev Skills（开发者）

> 工具名、参数、类型和默认值以运行时 `tools/list` 为唯一签名来源。本文件只讲任务路径；复杂 artifacts/relations 再读 Dev REFERENCE。

## 先定位 scope

上下文没有 project/system UUID 时不要猜：先 `get_project_info(action="list", include_scope_meta=true, include_system_meta=true)`。悬浮需求和 system 检索需要 Key 的 `system_scope`；项目产物提交需要对应 `project_scope`。

## 检索任务卡

- 查需求：`search_similar_requirements`；查实现/方案/数据源/踩坑：`search_code_snippets`。
- 精确需求编号、外部号或全量清单：`list_requirements`，不要用搜索拼全集。
- 已知需求看关联实现：`get_requirement_context`；评估变更影响：`analyze_impact_scope`。
- query 写“业务实体 + 动作/实现名”，如 `对账取数`、`ReconQueryService`、`medical_settlement_flow`。
- 先 `match_mode=all`；不足先降 `min_score`，再改 `any`。`any + min_score=0` 仅诊断。
- `score` 不是正确率：向量命中通常为余弦分，纯全文命中可能是 RRF 分。
- 空结果先看 `query_terms/degraded/candidates_total`；有结果但 `vector_score=null` 时再看该项 `vector_ready`。
- 大结果用 `fields` 裁剪；`candidates_total` 是 min_score 过滤后、top_n 截断前的候选数。

## 提交任务卡

先检索，随后只选一个分支：

1. **修正既有研发资产**：`update_node`，不要制造新节点。
2. **确有新增代码/方案/意图/踩坑**：`submit_dev_artifacts`。
3. **新产物需要挂需求**：优先传 `requirement_id`，让服务端自动建边，不要手写四类边。

自动建边方向统一为：

```text
Requirement -implements-> CodeSnippet
Requirement -realized_by-> Solution
Requirement -embodies-> DesignIntent
Requirement -described_by-> Pitfall
```

多需求锚定时省略 `requirement_id`，在 relations 中显式写“已有 Requirement UUID → 批次内产物 ref”；省略 `requirement_id` 不会禁用 relations。产物间的 `depends_on` 等关系也可显式声明。

## 提交后怎么判断状态

- `pending_review`：已成功提交，等待 admin；不要轮询、不要立即检索、不要重提。
- 审批中的批次不可修改；需要变更时请 admin 先 reject，再重新提交。
- 宽松模式只有 `approved + decision=auto_approved` 才已入库，使用 `created[].node_id`。
- `needs_human_review` 表示冲突仍待人工处理。
- 写入生效后用 `get_requirement_context(depth=1)` 验证图关系，不用向量搜索判断“是否已写入”。
- `affected` 是拟变更清单；只有 `status=approved` 才表示归属变更生效。

## 可用工具摘要

- **submit_dev_artifacts** — 批量提交研发产物与关系
- **update_node** — 修正研发资产；需求内容由 PM 维护
- **bind_requirement_to_project** — 仅可绑定可见悬浮需求到自己项目，不可解绑/改绑
- **search_similar_requirements** — 需求语义检索
- **search_code_snippets** — 研发资产检索
- **analyze_impact_scope** — 变更影响面
- **list_requirements** — 精确查询与分页清单，支持 fields 裁剪
- **get_requirement_context** — 需求关联上下文
- **get_project_info** — 项目、画像与可见 scope
- **get_node_info** — 节点归属和状态诊断
- **get_skill** — 按需读取本角色 SKILL/REFERENCE

## 角色边界

- Dev 可改 `CodeSnippet/Solution/DesignIntent/Decision/Pitfall`；Requirement 由 PM 维护。
- Dev 仅可绑定悬浮需求到自己项目；不可解绑、不可改绑。
- `ProjectProfile` 由 admin 维护，Dev 不直接修改。

## Skills 文件放置指南

优先读取 `memlake://skills/dev/SKILL`（或 `get_skill`），复杂 payload 再读 `memlake://skills/dev/REFERENCE`。仅客户端不支持 MCP Resources 时，将本文件放到 `.agents/skills/mem-lake-dev/SKILL.md` 并重启会话；无需从 GitHub 下载。
