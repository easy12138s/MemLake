---
name: mem-lake-admin-reference
description: "Mem Lake Admin 治理 payload、审批与授权决策参考；平铺参数以 tools/list 为准。"
version: 1.20.0
---

# Admin Reference（治理 payload 与决策表）

> 本文件不再是完整参数镜像。工具名、字段、类型和默认值以运行时 `tools/list` 为准。

## 新项目接入

### 1. 建项目画像

```python
manage_project_profile(
  action="create",
  project_id=None,  # 服务端生成并返回
  profile={
    "title": "示例项目",
    "content": "项目描述",
    "properties": {
      "name": "example-project",
      "description": "项目描述",
      "tech_stack": ["Python", "PostgreSQL"],
      "architecture": "MCP + PostgreSQL"
    },
    "tags": [],
    "work_dir": "/home/user/example-project",
    "repo": "example-project"
  }
)
```

`work_dir` 必填，支持 POSIX、Windows 盘符和 UNC 绝对路径；路径属于 Agent 本机，服务端不校验存在性。repo 是独立顶层字段，不要塞进 properties。

### 2. 建 system 并挂项目

```python
manage_system(action="create", name="示例系统", code="DEMO")
manage_system(action="add_projects", system_id="system-uuid", project_ids=["project-uuid"])
```

action 全集：`create/list/set_projects/add_projects/remove_projects/bind_keys/unbind_keys`。set_projects 是全量覆盖；日常挂载优先 add/remove，避免误清未传入项目。

### 3. 一次签发完整 Key

```python
create_access_key(
  role="dev",
  project_scope=["project-uuid"],
  system_scope=["system-uuid"],
  read_only=True,
  lax_mode=False,
  name="example-dev-readonly",
  owner="张三"
)
```

- read_only=true 只用于 PM/Dev，工具面固定为 list_requirements、两个 search、context、impact、project/node info、get_skill 共 8 个；admin 不可设置。
- 旧 Key 未声明 read_only 时保持原角色工具面。
- `set_access_key_mode` 的 lax_mode/read_only 至少传一个，未传字段不变；批量设置 read_only=true 时若目标含 admin 会整体拒绝。
- create/rotate 才返回明文；丢失可 rotate，彻底停用用 revoke。

## 审批决策表

| 场景 | 正确动作 |
|---|---|
| 已知 submission | 直接 `review_submission(action="auto")` |
| 单批待审批 | 默认 `review_auto_process` |
| 返回 auto_approved | 已写入，使用 created/edges_created |
| 返回 needs_human_review | 展示冲突并等待人类，不继续 auto 冲突项 |
| 人类明确通过 | review_approve，或 submission 级 approve |
| 人类明确拒绝 | review_reject，必须填写原因 |

`has_more` 只表示当前游标页后还有未处理批次；`remaining` 可能包含 needs_human_review。不得仅凭 remaining/has_more 重复 auto。只有确实需要处理后续页时才使用 after_batch_id 游标。

## 冲突检测与回执

- L0：关键标识精确兜底；L1：候选域；L2：关键属性；L3：内容语义。
- 宽松提交也只有 `decision=auto_approved` 才 approved；有冲突仍 pending_review。
- 审批中的批次不可修改；不能通过重提改变内容。
- 严格模式提交回执不保证包含新节点 ID；提交方应使用 external_id/source_doc 在审批后精确找回。

## 列表与运维

- review_pending_list/query_audit_log 返回 returned/has_more；total 为兼容字段，等同本页 returned。
- review_submission 使用 processed/remaining/has_more，语义不要混用。
- reindex_project_vectors 传 project_id 时重嵌该项目；缺省/null 时全库重嵌（含悬浮需求）。返回 task_id 后用 get_reindex_status 查询，不要在写入后反复语义搜索验证。项目请求可复用同项目或全库任务；全库请求须等待已有项目范围任务完成，不能复用项目任务冒充全库完成。
- 检索 score 向量命中通常为余弦分，纯全文命中可能是 RRF 分，非正确率。

## Skills 获取

读取 `memlake://skills/admin/SKILL`；本文件对应 `memlake://skills/admin/REFERENCE`，也可 `get_skill(file="REFERENCE")`。
