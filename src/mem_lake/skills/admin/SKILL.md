---
name: mem-lake-admin
description: "Mem Lake Admin：审批、Access Key、system 与项目画像治理。Triggers: 审批, 待审批, access key, 密钥, 项目画像, system, review_submission."
version: 1.20.0
---

# Admin Skills（管理员）

> 工具名、参数、类型和默认值以运行时 `tools/list` 为唯一签名来源。本文件只讲治理任务；复杂 payload 再读 Admin REFERENCE。

## 核心原则

- admin 负责审批、授权、画像、审计和运维，不代替业务角色提交知识内容。
- 无冲突可自动审批；有冲突必须向人类说明并等待明确决定，不能自行裁决。
- 所有检索仍受 project/system scope 约束；admin 检索必须显式传 project_id 或 system_id。

## 新项目与 Key 的唯一接入路径

```text
manage_project_profile(create)
→ manage_system(create，若 system 尚不存在)
→ manage_system(add_projects)
→ create_access_key(project_scope + system_scope + read_only)
```

1. 项目画像的 `work_dir` 必须是跨平台绝对路径；服务端不校验路径存在性。
2. `add_projects/set_projects` 和 Key 的项目授权都要求画像已存在，顺序不可颠倒。
3. `system_scope` 决定悬浮需求与 system 检索权限；不要只配 project 后假设 system 读权限已开放。
4. `read_only=true` 仅用于 PM/Dev，工具面固定为 8 个共享读工具；admin Key 禁止只读化以免锁死治理入口。
5. `set_access_key_mode` 可分别修改 lax/read_only，未传字段保持不变。
6. create/rotate 才返回明文；丢失可 rotate，身份彻底停用用 revoke。

## 审批任务卡

- 已知 submission：直接 `review_submission(action="auto")`，不要先枚举再逐批处理。
- 单批：默认 `review_auto_process`；仅当返回 `needs_human_review` 且人类明确决定后，才手动 approve/reject。
- 批量 auto 出现 `needs_human_review`：先向人类展示冲突，停止对冲突项继续 auto。
- `has_more` 只表示当前游标页后还有未处理批次；`remaining` 可能包含待人工冲突，不能作为重复 auto 的依据。
- reject 必须填写可操作原因。
- 宽松提交也只有 `decision=auto_approved` 才直接入库；冲突仍是 pending。

## 可用工具摘要

### 审批
- **review_pending_list** — 待审批队列与分页
- **review_submission** — 按 submission 批量 auto/approve/reject
- **review_auto_process** — 单批冲突检测与自动处理
- **review_batch_detail** — 批次完整 payload
- **review_approve** — 人类明确决定后的通过
- **review_reject** — 人类明确决定后的退回
- **get_submission** — submission 状态与时间线

### 授权与项目
- **create_access_key** — 一次配置角色、project/system scope 与 read_only
- **revoke_access_key** — 停用 Key
- **list_access_keys** — 查询实际 scope 和模式
- **update_access_key_scope** — 修改项目范围
- **rotate_access_key** — 保留 Key ID 换新明文
- **set_access_key_mode** — 修改 lax/read_only
- **manage_system** — system 创建、枚举、项目挂载与 Key 授权
- **manage_project_profile** — 直接维护项目画像
- **get_project_info** — 项目与可见范围查询

### 检索、审计与运维
- **search_similar_requirements** — 需求语义检索
- **search_code_snippets** — 研发资产检索
- **analyze_impact_scope** — 影响面分析
- **check_requirement_conflicts** — 冲突排查
- **list_requirements** — 需求清单与精确过滤
- **get_requirement_context** — 需求上下文
- **get_node_info** — 节点归属诊断
- **list_knowledge** — 项目知识节点枚举
- **query_audit_log** — 审计追溯
- **reindex_project_vectors / get_reindex_status** — 项目/全库向量重建与进度；缺省 project_id 全库重嵌（含悬浮需求）
- **get_graph_stats / get_graph_quality_report** — 图规模与质量
- **generate_rule_edges** — 规则边批次生成
- **get_skill** — 按需读取 SKILL/REFERENCE

## Skills 文件放置指南

优先读取 `memlake://skills/admin/SKILL`（或 `get_skill`），复杂 payload 再读 `memlake://skills/admin/REFERENCE`。仅客户端不支持 MCP Resources 时，将本文件放到 `.agents/skills/mem-lake-admin/SKILL.md` 并重启会话；无需从 GitHub 下载。
