# Mem Lake

**研发团队的共享知识图谱底座。** 团队里每个角色的 AI 通过同一份 MCP 服务读写结构化知识（需求、代码、方案、设计意图、决策、踩坑及其关系），产出自动沉淀，任何人的 AI 都能检索消费。

## 解决什么问题

团队里每个人都在用 AI 编程工具，但知识是割裂的。

PM 调研了半天需求，AI 帮忙梳理了 PRD、分析了影响范围、检测了冲突——这些上下文只留在 PM 自己的会话里。开发接手时，AI 对新需求一无所知，开发者得重新把需求文档贴进去，或者再跑一遍检索。

更糟的是，老张写的模块只有老张的 AI 知道。老张休假了，小李接手，AI 完全不知道这个模块的设计意图、为什么当时选了方案 A 而不是方案 B、踩过什么坑。小李只能翻代码猜，或者打电话。

传统知识库也解决不了这个问题。团队文档库里，一篇篇文档是彼此独立的：需求是需求、方案是方案、踩坑是踩坑，互相之间没有关联。AI 拿到一篇文档，不知道它和另一篇是什么关系；开发者问"这个需求改起来会影响什么"，AI 也不知道该去哪几篇文档里找上下文。

Mem Lake 的答案：**让团队共享一份知识记忆，而不需要专门找人维护它**。不需要单独部署一个 Agent 来做这件事——团队里每个人本来就在用 AI 干活，PM 的 AI 在梳理需求，开发者的 AI 在写代码，这些 AI 产出的东西自动沉淀到共享图谱里，每个人既是贡献者也是受益者。分布式地建，集中式地用。

## 部署与使用

```bash
cp .env.example .env
docker compose --env-file .env -f deploy/docker-compose.yml up -d --build
```

三个容器：PostgreSQL（pgvector + Apache AGE + zhparser）、Embedding 服务（Qwen3-Embedding-0.6B）、Mem Lake 应用。MCP 网关在 `http://localhost:8000/mcp`。

MCP 客户端配置：

```json
{
  "mcpServers": {
    "mem-lake": {
      "url": "http://localhost:8000/mcp",
      "headers": { "X-MCP-Key": "ak_xxx.xxx" }
    }
  }
}
```

接入后 AI 只能看到当前 Key 的工具面（pm 18 / dev 11 / admin 32；read_only 为 8）：pm 负责需求发布与关系治理，dev 负责研发产物提交，admin 负责审批、授权、画像与查询，不代 PM/Dev 写入。PM/Dev 默认走审批；宽松模式仅无冲突时自动入库，项目画像由 admin 直写。

## 详细文档

部署、首次接入、配置、备份恢复与日常运维见 [DEPLOYMENT.md](DEPLOYMENT.md)；知识模型与核心概念见 [项目定位与核心概念](docs/wiki/01-项目定位与核心概念.md)；Agent 工具与工作流程见 [工具手册](docs/wiki/03-工具手册.md)；完整文档导航见 [Wiki 首页](docs/wiki/Home.md)。

## 友情链接

- [dsh-memlake-panel](https://github.com/easy12138s/dsh-memlake-panel)：MemLake 的 DeepSeek Harness 工作台插件。
