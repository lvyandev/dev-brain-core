# Dev Brain

跨设备、双域强隔离的 AI 编程助手**记忆中枢 + 统一知识库/技能服务 + Web 控制台**。

- **零外部依赖**：纯 Python 3.11+ 标准库 + SQLite FTS5，开箱即用，单进程内存占用低。
- **双域强隔离（`personal` | `work`）+ 高敏目录熔断**：个人项目、工作区目录（`~/Workspace/...`）与高敏凭据目录（`/.secure/`、`/.ssh/`、`/.gnupg/`、`/secrets/`）严格隔离，严禁跨环境串台，服务端自动拦截明文密码与 Token 写入。
- **全客户端通用**：原生提供 Antigravity 插件（含 `SessionStart` 注入与本地核心技能），并通过 `connect-device.py` 一键接入 Claude Code、Codex、Gemini CLI、Cursor。
- **内置 Web 控制台（`/panel`）**：支持记忆在线检索/编辑/迁移/归档、协作偏好维护、跨端待办管理、知识库在线编辑、版本 Diff 对比与无损回滚、工作目录路由沙盒测试。

---

## 快速开始：2 分钟本机运行

### 1. 启动本地服务端

```bash
git clone https://github.com/lvyandev/dev-brain-core.git ~/dev-brain
cd ~/dev-brain
./scripts/start-local.sh
```

首次启动会自动：
1. 生成 `~/.config/dev-brain/config.json`（权限 `0600`，含随机生成的 `db_...` API Key）；
2. 将 `kb-template/` 初始化到 `~/.local/share/dev-brain/kb`；
3. 在 `http://127.0.0.1:3440` 启动 MCP 服务与本机 Web 控制台（`http://127.0.0.1:3440/panel`）。

### 2. 一键接入本机客户端

另开一个终端窗口（默认 dry-run 预览，确认无误后加 `--apply` 写入）：

```bash
python3 ~/dev-brain/scripts/connect-device.py
python3 ~/dev-brain/scripts/connect-device.py --apply
```

脚本会自动探测并配置本机已安装的 **Antigravity、Claude Code、Codex、Gemini CLI、Cursor**：
- Antigravity：安装到 `~/.gemini/config/plugins/dev-brain`（保留其他已有插件不动）；
- 其他客户端：安装共享桥接脚本 `~/.local/share/dev-brain/mcp_stdio_bridge.py`，将配置写入对应客户端配置文件，并使用 `<!-- dev-brain:start --> ... <!-- dev-brain:end -->` 标记块更新通用规则（绝不覆盖你原有的规则）；
- 可选参数：`--no-doc-mcps` 仅接入 `dev-brain`，跳过第三方免费文档 MCP（`context7` / `deepwiki` / `microsoft-learn` / `cloudflare-docs`）；`--clients antigravity,claude` 指定客户端范围；`--overlay <manifest.json>` 叠加私有 MCP、本地技能或 `AGENTS.md` 片段。

---

## Docker / VPS 自托管（多设备跨端同步）

如果你希望在笔记本、台式机、Linux 服务器之间共享记忆与知识库，可用 Docker 部署到任意服务器：

### 1. 配置并启动容器

```bash
cp .env.example .env
# 编辑 .env，将 DEV_BRAIN_API_KEYS 替换为高强度随机密钥，例如：
# python3 -c "import secrets; print('db_' + secrets.token_hex(24))"

docker compose up -d --build
```

默认配置：
- 仅绑定 `127.0.0.1:3440:3440`（建议配合 Nginx / Caddy / Cloudflare Tunnel 提供 HTTPS 反向代理）；
- 启用 `DEV_BRAIN_PANEL_MODE=token`，访问 Web 控制台时需输入 `DEV_BRAIN_API_KEYS` 中的密钥登录（签发 `HttpOnly; SameSite=Lax` 会话 Cookie）；
- 数据与知识库持久化在宿主机 `./data` 与 `./kb`。

Nginx 反向代理参考片段：

```nginx
location / {
    proxy_pass http://127.0.0.1:3440;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

### 2. 将任意客户端接入远程服务端

```bash
python3 ~/dev-brain/scripts/connect-device.py \
  --url https://your-domain.example.com/mcp/dev-brain \
  --api-key "<YOUR_API_KEY>" \
  --apply
```

多台设备可分配多个逗号分隔的密钥（或通过 `DEV_BRAIN_API_KEYS_FILE` 指定带设备名称的 JSON 清单），控制台审计流会自动区分来源设备。

---

## Web 控制台预览

内置 Web 控制台（`/panel`）支持桌面端与移动端响应式布局（含浅色/深色主题、卡片化表格、记忆在线检索与迁移、知识库编辑与版本 Diff 回滚、路由沙盒验证）：

| 桌面端总览 | 移动端自适应 |
| :---: | :---: |
| ![Desktop Panel](docs/images/panel-desktop.png) | ![Mobile Panel](docs/images/panel-mobile.png) |

---

## 核心架构与双域隔离模型

| 作用域 / 域 | `project_id` 示例 | 触发与路由方式 | 跨项目/晋升边界 |
| :--- | :--- | :--- | :--- |
| **个人域 (`personal`)** | `my-org/web-app`、`shared`、`global` | 匹配 `project_registry.json` 中的目录规则，或显式传 `project_id` | 同域内可通过 `include_infra=true` 叠合 `shared`；仅个人域支持晋升到知识库 `kb/` |
| **工作域 (`work`)** | `work/client-app`、`work/shared` | 命中 `DEV_BRAIN_WORK_ROOTS`（默认 `workspace,ideaprojects,work-company`）子目录自动锁定为 `work/<目录名>` | 与 `personal` 域严格物理隔离，禁止晋升到个人知识库 |
| **高敏熔断 (`local-isolated`)** | `None` | 路径包含 `/.secure/`、`/secrets/`、`/.ssh/`、`/.gnupg/`、`/private-vault/` | 客户端桥接自动隐去 `X-Dev-Brain-Cwd`，服务端 fail-closed 拒绝读写 |

### 注册个人项目

打开 Web 控制台「**隔离与路由**」页签，或在 `data/project_registry.json` 中添加项目映射：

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

- `patterns`：本地仓库路径片段（支持跨 macOS / Linux / Windows 写法）；
- `doc_patterns`：仅限个人域文档与技能路径匹配（用于 `kb_read` / `skill_get` 叠合对应项目的活跃记忆）。

### 私有叠加层扩展（`DEV_BRAIN_EXT_CONFIG` & `--overlay`）

如果你希望将本仓库作为**公有基座**（例如通过 `git submodule` 引用），同时保留自己的默认项目清单、同义词、品牌文案或私有 MCP 配置，无需分叉修改服务端代码，只需提供一份外置 JSON（通过 `DEV_BRAIN_EXT_CONFIG=/path/to/server_overrides.json` 加载）：

```json
{
  "default_shared_project_id": "shared",
  "default_projects": [
    {
      "project_id": "my-org/web-app",
      "domain": "personal",
      "label": "My Web App",
      "patterns": ["/projects/web-app", "my-org/web-app"],
      "doc_patterns": ["web-app"],
      "inherits_infra": true
    }
  ],
  "extra_domain_synonym_groups": [
    ["k8s", "kubernetes", "helm", "集群"]
  ],
  "panel_brand_title": "My Dev Brain"
}
```

客户端接入同样支持 `--overlay <manifest.json>` 叠加私有 MCP、本地技能或规则片段：

```bash
python3 ~/dev-brain/scripts/connect-device.py \
  --overlay ~/my-dev-brain-overlay/overlay/manifest.json \
  --apply
```

---

## 备份与恢复

### 热备份（SQLite 在线一致快照）

```bash
python3 server/backup.py \
  --data-dir ~/.local/share/dev-brain/data \
  --kb-dir ~/.local/share/dev-brain/kb \
  --out-dir ~/.local/share/dev-brain/backups \
  --keep 14
```

脚本通过 `sqlite3.Connection.backup()` + `PRAGMA quick_check` 生成一致性压缩包（`0600` 权限），并自动维护 `latest.tar.gz` 软链接。

### 恢复

先停止 `dev-brain` 进程，再解压覆盖 `data/` 与 `kb/` 后重启即可：

```bash
tar -xzf ~/.local/share/dev-brain/backups/latest.tar.gz -C ~/.local/share/dev-brain/
```

---

## 环境变量参考

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `DEV_BRAIN_HOST` | `127.0.0.1` | 服务端监听地址（容器内设 `0.0.0.0`） |
| `DEV_BRAIN_PORT` | `3440` | 服务端监听端口 |
| `DEV_BRAIN_DATA_DIR` | `~/.local/share/dev-brain/data` | SQLite 数据库与 `project_registry.json` 目录 |
| `DEV_BRAIN_KB_DIR` | `~/.local/share/dev-brain/kb` | Markdown 知识库与云端技能目录 |
| `DEV_BRAIN_AUTH_MODE` | `static` | `static`（本地静态密钥）或 `bearer_verify`（转发上游校验） |
| `DEV_BRAIN_API_KEYS` | 空 | 逗号分隔的客户端 Bearer API Key 列表 |
| `DEV_BRAIN_API_KEY` | 空 | 单密钥快捷环境变量 |
| `DEV_BRAIN_API_KEYS_FILE` | 空 | 密钥文件路径（支持 JSON 命名密钥清单或逐行文本） |
| `DEV_BRAIN_PANEL_MODE` | `loopback` | `loopback`（仅本机免登）、`token`（API Key 登录 Cookie）、`disabled`（关闭） |
| `DEV_BRAIN_WORK_ROOTS` | `workspace,ideaprojects,work-company` | 自动归入 `work/<项目>` 的父级目录名列表 |
| `DEV_BRAIN_EXT_CONFIG` | 空 | 可选外置 JSON 覆盖文件（自定义共享基线 ID、同义词、脱敏正则、桥接协议等） |
| `DEV_BRAIN_CALLER_KEYS_PATH` | 空 | 上游调用者密钥映射 JSON 路径（用于 `bearer_verify` 模式解析设备名） |

---

## 目录结构

```text
dev-brain-core/
├── .github/workflows/ci.yml        # 单测 + 脱敏守卫 + Docker 冒烟 CI
├── docs/images/                    # Web 控制台脱敏预览截图（桌面/移动端）
├── server/
│   ├── dev_mcp_server.py           # Streamable HTTP MCP + Web 控制台后端（纯标准库）
│   ├── panel_ui.py                 # Web 控制台前端资源与登录页模板
│   ├── backup.py                   # SQLite 在线一致性热备份脚本
│   └── dev-brain.service.example   # systemd 部署单元示例
├── antigravity-plugin/             # Antigravity 独立插件包（MCP 桥接 + Hook + 技能）
├── kb-template/                    # 开箱即用的知识库与技能初始模板
├── scripts/
│   ├── start-local.sh              # 本机一键启动脚本
│   ├── connect-device.py           # 多客户端（Antigravity/Claude/Codex/Gemini/Cursor）一键接入
│   ├── oss-guard.py                # 开源仓库敏感词与占位符守卫脚本
│   ├── install-antigravity-plugin.sh
│   └── docker-entrypoint.sh
├── tests/                          # 单元测试与端到端集成测试
├── Dockerfile
├── docker-compose.yml
├── .env.example
└── LICENSE
```

## License

[MIT](LICENSE)
