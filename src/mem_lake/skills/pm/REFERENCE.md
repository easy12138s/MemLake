---
name: mem-lake-pm-reference
description: "Mem Lake PM 复杂 payload 与回执决策参考；平铺参数以 tools/list 为准。"
version: 1.20.0
---

# PM Reference（复杂 payload 与决策表）

> 本文件不再是完整参数镜像。工具名、字段、类型和默认值以运行时 `tools/list` 为准；这里只保留嵌套结构和容易出错的约束。

## 单条需求 payload

```python
publish_requirement(
  system_id="system-uuid",
  project_id=None,  # None=悬浮需求；项目需求传项目 UUID
  requirement={
    "title": "对账明细支持按期间查询",
    "content": "背景、范围、业务规则与边界条件……",
    "properties": {
      "priority": "P1",
      "module": "医保账目",
      "acceptance_criteria": "1. 可按期间查询；2. 金额口径一致",
      "external_id": "ADO-1843",
      "source_doc": "云HIS-三期-v2.20#对账明细"
    },
    "tags": ["对账"]
  },
  related={"supersedes": ["旧需求UUID"]},
  operation_id="pm-recon-1843-v1"
)
```

- `priority/module` 必填；验收标准、source_doc、external_id 等按 schema 选填。
- requirement_key 由服务端分配，不自造，也不传 requirement_id。
- `related.supersedes/relates_to` 只接受已有 Requirement UUID。
- `external_id/source_doc` 是严格模式审批后精确找回节点的稳定锚点。

## 批量需求

```python
requirements=[{
  "client_ref": "RECON-001",
  "requirement": {
    "title": "需求标题",
    "content": "需求正文",
    "properties": {"priority": "P1", "module": "医保账目"}
  },
  "project_id": None,
  "related": None
}]
```

同一 payload 先 `validate_requirements`，修正所有 errors 后再 `publish_requirements`。每条需求独立审批；`client_ref` 在提交内唯一，`operation_id` 是幂等前缀，实际键为 `<operation_id>:<client_ref>`。

## 两个既有需求补边

```python
update_requirement_relations(relations=[{
  "from_ref": "SYS-1844",       # 也可用 from_id=UUID
  "to_ref": "ADO-1843",         # 也可用 to_id=UUID
  "relation_type": "supersedes"
}])
```

同侧端点必须二选一：`from_id/from_ref`、`to_id/to_ref`，不能混用。ref 支持 requirement_key/external_id；歧义或不存在会明确报错。不要引用尚未发布的新需求。

## update_node 与归属

- 项目内节点必须传 project_id；**留空 = 更新悬浮需求**。
- `ProjectProfile` 由 admin 维护，不能通过本工具修改。
- 审批中的批次不可修改，也不要用原发布工具重提；需要变更请先 reject，已审批内容修正才用 update_node。
- `bind_requirement_to_project` 的 affected 是拟变更清单，pending_review 时未生效；approved 后才能宣告完成。

## 回执决策表

| 回执 | 含义 | 下一步 |
|---|---|---|
| `pending_review + mode=strict` | 已提交，待审批 | 告知用户，停止，不轮询 |
| `approved + decision=auto_approved` | 宽松模式已入库 | 使用 created[].node_id |
| `decision=needs_human_review` | 冲突待人工 | 停止，等待人类 |
| `affected + pending_review` | 拟绑定/解绑清单 | 不得宣告生效 |
| `mode=lax_global_off` | 全局宽松关闭，已按严格提交 | 按 pending_review 处理 |

## 检索决策

- 精确查 requirement_key/external_id/module/source_doc：`list_requirements`。
- 需求语义：`search_similar_requirements`；实现与数据源：`search_code_snippets`。
- `fields` 只保留必要字段；搜索候选不是全集。
- `score` 向量命中通常为余弦分，纯全文命中可能是 RRF 分，均非正确率。
- `candidates_total` 是 min_score 过滤后、top_n 截断前候选数。

## Skills 获取

读取 `memlake://skills/pm/SKILL`；本文件对应 `memlake://skills/pm/REFERENCE`，也可 `get_skill(file="REFERENCE")`。
