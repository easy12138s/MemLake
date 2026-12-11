---
name: mem-lake-dev-reference
description: "Mem Lake Dev artifacts/relations 复杂 payload 与回执决策参考；平铺参数以 tools/list 为准。"
version: 1.20.0
---

# Dev Reference（复杂 payload 与决策表）

> 本文件不再是完整参数镜像。工具名、字段、类型和默认值以运行时 `tools/list` 为准。

## 最小研发产物 payload

```python
submit_dev_artifacts(
  project_id="project-uuid",
  requirement_id="requirement-uuid",
  artifacts={
    "code_snippets": [{
      "ref": "ReconQueryService",
      "title": "对账读模型",
      "content": "关键实现与约束……",
      "properties": {
        "name": "ReconQueryService",
        "type": "class",
        "responsibility": "按机构和期间读取本地结算流水",
        "file_path": "src/recon/query_service.py",
        "language": "python"
      },
      "tags": ["对账"]
    }],
    "solutions": [],
    "design_intents": [],
    "pitfalls": []
  },
  operation_id="dev-recon-query-v1"
)
```

各类 properties 必填要点：

| 类型 | 必填属性 |
|---|---|
| CodeSnippet | name / type / responsibility / file_path |
| Solution | version / approach |
| DesignIntent | rationale / trade_offs |
| Pitfall | symptom / root_cause / solution；severity 存在时须为 P0~P3 |

## 自动建边与手写关系

传 `requirement_id` 时自动建立：

```text
Requirement -implements-> CodeSnippet
Requirement -realized_by-> Solution
Requirement -embodies-> DesignIntent
Requirement -described_by-> Pitfall
```

多需求锚定时省略 `requirement_id`，在 relations 中为每个需求写：

```python
relations=[{
  "from_ref": "已有RequirementUUID",
  "to_ref": "ReconQueryService",  # 批次内产物 ref
  "relation_type": "implements"
}]
```

**不要写成 `ReconQueryService → Requirement`，方向不可写反。** 省略 requirement_id 时 relations 仍正常解析；无需求的游离知识会挂到项目画像。

产物间关系可按业务语义手写，例如 `CodeSnippet A -depends_on-> CodeSnippet B`、`CodeSnippet -realized_by-> Solution`、`Solution -embodies-> DesignIntent`。from_ref/to_ref 均可使用批次内 ref 或已有节点 UUID。

## 角色与归属约束

- 需求内容由 PM 维护；Dev 只能修改 CodeSnippet/Solution/DesignIntent/Decision/Pitfall。
- Dev **仅可绑定悬浮需求**到自己 project_scope 内的项目；**不可解绑、不可改绑**。
- `ProjectProfile` 由 admin 维护，不能用 update_node 修改。
- 审批中的批次不可修改或重提；需要变更请先 reject，已审批资产修正才用 update_node。

## 回执决策表

| 回执 | 含义 | 下一步 |
|---|---|---|
| `pending_review` | 已提交，待审批 | 停止，不轮询、不立即搜索 |
| `approved + auto_approved` | 已入库 | 使用 created[].node_id 和 edges_created |
| `needs_human_review` | 冲突待人工 | 停止，等待人类 |
| `affected + pending_review` | 拟归属变更 | 不得宣告绑定完成 |

验证已生效的关联用 `get_requirement_context(depth=1)`，不要用向量搜索判断写入是否生效。

## 检索字段与诊断

- 两个 search 工具的 fields：node_id/title/node_type/score/vector_ready 恒回；可选 content/vector_score/source/properties/tags。
- `candidates_total` 是 min_score 过滤后、top_n 截断前候选数，不是过滤前，也不是全集。
- `score` 向量命中通常为余弦分，纯全文命中可能是 RRF 分，不能统一套 0.85。
- `truncated=true` 可增大 top_n；需求全集仍用 list_requirements。
- 空结果先看 query_terms/degraded/candidates_total；有结果项后才能检查该项 vector_ready。

## Skills 获取

读取 `memlake://skills/dev/SKILL`；本文件对应 `memlake://skills/dev/REFERENCE`，也可 `get_skill(file="REFERENCE")`。
