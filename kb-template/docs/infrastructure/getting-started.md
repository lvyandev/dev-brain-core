# Dev Brain 知识库入门指南

本文档是 Dev Brain 统一知识库（Knowledge Base）的起始示例，位于 `kb/docs/infrastructure/getting-started.md`。

## 目录结构约定

Dev Brain 服务端会自动扫描并建立以下目录的 SQLite FTS5 全文索引：

| 目录 | 作用域 (`scope`) | 适用内容 |
| :--- | :--- | :--- |
| `rules/*.md` | `rules` | L0 全局协作基线（如 `rules/AGENTS.md`） |
| `docs/**/*.md` | `infrastructure` | 环境架构、部署运维手册、公共服务规范 |
| `skills/<name>/SKILL.md` | `skills` | 可跨项目复用的标准化操作流程（SOP） |

## 实时记忆叠合（Live Memory Overlays）

- 当智能体调用 `kb_read` 或 `skill_get` 时，服务端会自动检索同一归属作用域（如 `shared` 或 `global`）内的活跃项目记忆，并以 `live_memory_overlays` 附加在返回结果中。
- 在个人域（`personal`）下，可通过 `memory_promote_to_kb` 或 Web 控制台「记忆晋升工作台」将高权重记忆合并固化到本文档或对应技能中；每次修改均保留完整快照，支持一键 `kb_rollback`。

## 注册你的项目

在 Web 控制台的「隔离与路由」页面（或编辑 `data/project_registry.json`），为每个个人仓库配置 `project_id` 与目录匹配规则 `patterns`：

```json
{
  "project_id": "my-org/web-app",
  "domain": "personal",
  "label": "My Web App",
  "patterns": ["/projects/web-app", "my-org/web-app"],
  "doc_patterns": ["web-app"],
  "inherits_infra": true
}
```
