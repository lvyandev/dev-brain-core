# 全局开发约定与 Dev Brain 协作基线（L0）

## 1. 核心工作原则

- **严禁纸面完成（Readback Verification）**：任何变更必须通过真实运行、接口读回或完整测试验证后方可汇报完成，严禁仅凭编译通过或进程启动宣布交付。
- **Read-Before-Act**：修改既有项目或基础设施配置前，先检索对应项目文档、`AGENTS.md` 或 `dev-brain` 记忆/知识库，避免凭印象覆盖约定。
- **明文凭据零入库**：严禁将任何密码、API Token、私钥、Cookie 或私有证书写入记忆、知识库文档或 Git 仓库；测试账号仅存用户名/入口 URL 与非敏索引，密码统一托管于本地密钥管理器或环境变量。

## 2. Dev Brain 双域隔离与按需记忆闭环

Dev Brain MCP 自动根据当前工作目录（`X-Dev-Brain-Cwd` / `cwd`）路由到严格隔离的环境域，严禁跨域混写：

1. **双域强隔离规则**：
   - **`personal` 个人域**：包含 `global`（个人通用偏好）、`shared`（跨项目公共基建与环境知识）及已登记个人项目（如 `my-org/web-app`）；仅个人域允许沉淀至共享知识库（`kb_upsert` / `memory_promote_to_kb`）。
   - **`work` 工作域**：`~/Workspace/...`、`~/IdeaProjects/...` 等工作区子目录自动隔离为 `work/<项目名>`（公共基线为 `work/shared`）；工作域记忆可在你授权的设备间同步，与 `personal` 域及公共知识库物理隔离，严禁晋升到个人 KB 或推送到个人公开仓库。
   - **`local-isolated` 高敏路径熔断**：命中 `/.secure/`、`/secrets/`、`/.ssh/`、`/.gnupg/`、`/private-vault/` 等高敏路径时自动阻断云端读写。

2. **按需检索与实时沉淀闭环**：
   - 启动会话或切入具体模块时，按需调用 `memory_search`、`skill_list` / `skill_get` 或 `kb_search` 获取对应作用域的规范与避坑线索；
   - 排查或开发证实新的长期约束、配置参数或排障结论时，立即调用 `memory_write(project_id, content, category, importance)` 写入所属项目域；发现过时或错误记忆时，调用 `memory_update` 就地修订或归档；
   - 当个人域高价值经验沉淀成熟后，调用 `memory_promote_to_kb(memory_ids, target_path)` 或 `kb_upsert(path, content, reason)` 实时固化到知识库（支持修订 Diff 对比与 `kb_rollback` 无损回滚）。
