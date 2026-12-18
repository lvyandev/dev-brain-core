---
name: example-sop
description: 示例云端技能：展示如何通过 Dev Brain 的 skill_list / skill_get 托管跨设备可复用的标准化操作流程（SOP）。
---

# 示例技能：标准化发布前检查清单 (example-sop)

这是一个放在 `kb/skills/example-sop/SKILL.md` 的示例云端技能。你无需在每台电脑手动复制它——只要接入 Dev Brain MCP，所有客户端都能通过 `skill_list` 与 `skill_get("example-sop")` 按需读取。

## 执行步骤

1. **确认工作目录与域隔离**：核对当前仓库属于 `personal` 还是 `work`，确保变更只影响目标项目。
2. **运行自动化测试**：在本地完整执行单元测试与语法检查，确认零失败。
3. **验证配置与敏感信息脱敏**：确认无任何明文密码、Token 或私钥进入待提交变更。
4. **真实读回验收**：服务启动或配置更新后，执行真实接口/页面读回检查，确认最终状态符合预期。
5. **沉淀经验**：若本次过程发现新的长期约束，使用 `memory_write` 写入当前项目域，或更新对应文档。
