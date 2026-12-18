---
name: knowledge-keeper
description: Use when you have completed a reusable task, solved a non-trivial problem, or discovered environment facts worth persisting — this skill defines the 5-layer knowledge routing, single-source-of-truth baseline, and Dev Brain MCP real-time documentation sync protocol.
---

# Knowledge Keeper — 经验沉淀与知识维护规范

本规范用于指导如何正确、精炼、按**适用范围（Scope）**分流沉淀系统事实与可复用经验，**严禁机械记录流水账，严禁无序写回全局规则文件**。

---

## 一、核心准则：范围优先于重要性

在决定经验或事实写往何处时，**首先判断适用范围，绝不单纯凭“重要性/风险高低”往全局塞**：

- 即使是高危红线，只要属于特定仓库或特定环境，它就是**项目/环境级规则**，必须写入对应项目文档或该项目域记忆；
- 全局 `AGENTS.md`（L0）仅保留**全局工作约定与导航入口**，而非大杂烩；
- 遵循**单一权威来源（Single Source of Truth）**：一个事实只有一个维护主干，其他地方仅作索引引用，杜绝多处抄录导致版本分裂。

---

## 二、五层分流体系与权威归宿

| 层级 | 存储位置 | 职责定位 | 典型内容 |
| :--- | :--- | :--- | :--- |
| **L0 全局导航基线** | `rules/AGENTS.md` | **全局协作偏好、通用安全红线、环境与项目索引** | 沟通风格、读回验收规范、凭据脱敏原则、项目域路由约定 |
| **L1 实体项目级规则** | `$PROJECT/AGENTS.md`<br>`$PROJECT/docs/*.md` | **单个代码仓库的核心架构、边界约束、构建与测试规范** | 仓库目录约定、特定依赖兼容性限制、发布前检查清单 |
| **L2 基础设施文档** | `kb/docs/infrastructure/*.md` | **跨项目公共服务、容器部署、网络或运维规范** | Docker 部署拓扑、反代规则、备份恢复流程、环境变量表 |
| **L3 通用领域技能** | `kb/skills/<name>/SKILL.md` | **跨项目复用的标准化操作流程（SOP）与通用排障方法论** | 发布检查清单、Git 工作流、测试与验收 SOP |
| **L4 动态经验池** | `dev-brain` MCP (`memory_write`) | **跨会话排障中发现、尚未固化进文档的活跃经验与避坑线索** | 跨设备共享的短期避坑记录；成熟后通过 `memory_promote_to_kb` 固化并归档 |
| **不沉淀** | （保留在当前会话） | **瞬态调试过程与一次性结论** | 临时单步报错、偶发超时、单次测试日志、未经验证的推测 |

---

## 三、沉淀写入范式与避坑对照

### 1. 拒绝“将局部微观业务塞入全局”

- ❌ **错误**：把某个 Web 服务特有的 Redis key 前缀或单次部署命令写入全局 `AGENTS.md`。
- ✅ **正确**：写入该项目专属的 `$PROJECT/docs/*.md` 或使用 `memory_write(project_id="my-org/web-app", ...)` 记录在对应项目域。

### 2. 拒绝“排障复盘流水账”

- ❌ **错误**：
  > “某服务因参数 A 默认值太小导致异常，排查了参数 B 无效，最后翻 Issue 改成 X。”
- ✅ **正确**（直接记录当前结论与校验入口）：
  > “生产配置必须显式设置 `parameter_a=value_x`（默认值在高并发下会导致队列溢出）。核查方式：`grep -c 'queue is full' app.log`。”

### 3. 拒绝“退役系统墓志铭”

- ❌ **错误**：在文档中长期保留已废弃旧系统的历史对比流水账。
- ✅ **正确**：直接移除废弃系统的过时陈述，只声明当前生效方案。

### 4. 严禁明文凭据外泄

- ❌ **错误**：在文档或记忆中记录 API Token、密码或私钥。
- ✅ **正确**：仅记录非敏感的环境变量名或凭据获取路径（如“密码通过环境变量 `SERVICE_TOKEN` 注入”）。

---

## 四、Dev Brain MCP 实时自更新闭环

1. **写入与就地修订**：
   - 验证新事实后调用 `memory_write(project_id, content, category, importance)` 写入对应域；
   - 严禁跨域混写（`work/*` 工作域记忆绝不晋升到 `personal` 知识库或公开 Git 仓库）；
   - 需要更新已有记忆的文本、分类或权重，或恢复已归档条目时，使用 `memory_update` 就地修改，避免重复堆积。
2. **实时热晋升**：
   - 当个人域高价值记忆成熟为长期规则或运维变更时，调用 `memory_promote_to_kb(memory_ids, target_path, archive_promoted=True)`（或在 `memory_write` 时直接传 `promote_to_kb_path`）或 `kb_upsert(path, content, reason)`；
   - 服务端会立即写入磁盘、重建 SQLite FTS5 索引并保留完整快照，支持在 Web 控制台对比 Diff 或调用 `kb_rollback` 无损回滚。
3. **定期巡检收敛**：
   - 定期调用 `memory_consolidate_candidates(project_id)` 检出高权重活跃记忆并批量固化归档，保持 L4 经验池精炼高信噪比。

---

## 五、沉淀执行前强制核对清单 (Gating Checklist)

- [ ] **范围与域判定**：属于 L0/L1/L2/L3 还是 L4？`personal` 与 `work` 是否严格隔离？
- [ ] **单一权威来源**：是否检索并更新了既有文档，避免多处重复抄录？
- [ ] **去叙事化**：是否剔除了“排查了/后来改成”等过程废话，只保留可执行的当前事实？
- [ ] **凭据零明文**：是否绝对不含密码、API Key、Token 或私钥？
- [ ] **真实读回验证**：所有结论是否经过实际执行或接口读回确认？

---

## 六、主动变动探测与提议模板

当会话中完成架构变更、修改核心配置、排障推翻既有结论或新增/下线服务时，可在常规结果汇报后附带【知识沉淀与文档同步提议】：

```markdown
---
💡 **【知识沉淀与文档同步提议】**
- **涉及项目/域**：`<project_id>`（`personal` / `work`）
- **目标归宿**：`<如 memory_write(project_id=...) 或 docs/infrastructure/xxx.md>`
- **拟沉淀内容摘要**：
  - `<精炼结论与约束>`
- **关联清理**：
  - `<如：建议通过 memory_update / memory_archive 归档旧记忆 #xxx>`
```
