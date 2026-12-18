---
name: github-ops
description: "Use when user asks to manage GitHub repos (fork, clone, branch, commit, push, PR, issue), search code, download releases, or inspect GitHub API rate limits using git and the gh CLI."
version: 1.0.0
license: MIT
---

# GitHub 自动化协作与安全操作指南 (`github-ops`)

本技能提供基于本机 `gh` CLI 与 `git` 的标准化 GitHub 仓库协作流程，遵循凭据安全与破坏性操作保护红线。

## 1. 认证核验与隐私保护

```bash
# 核验当前本机 gh 登录状态（不打印 Token）
gh auth status
gh api user --jq '{login:.login}'
gh api repos/<owner>/<repo> --jq '{full_name,private,default_branch}'
```

若本机未登录，引导用户在终端执行交互授权：`gh auth login --hostname github.com --git-protocol https --web`。

### 邮箱隐私保护（应对 `GH007` 拦截）

若远端拒绝包含私人邮箱的提交，可仅针对单次提交使用 GitHub `noreply` 地址（不改动全局 Git 配置）：

```bash
GH_LOGIN=$(gh api user --jq .login)
GH_ID=$(gh api user --jq .id)
git -c "user.name=$GH_LOGIN" \
    -c "user.email=$GH_ID+$GH_LOGIN@users.noreply.github.com" \
    commit -m "<message>"
```

## 2. 安全红线

1. **凭据零打印**：严禁在回复、日志或公开仓库中输出 `gh auth token` 或任何密钥/PAT。
2. **破坏性操作先确认**：执行以下不可逆操作前必须先向用户说明影响并获得明确同意：
   - `git push --force` / `git push --force-with-lease`
   - 删除远端分支（`git push origin --delete <branch>`）
   - 删除或转移仓库（`gh repo delete`）
   - 改写已推送到共享分支的提交历史
3. **禁止盲推**：推送前确认目标远端、分支名与 `git status` / `git diff`，确认未混入 `.env`、数据库文件或敏感信息。

## 3. 常用操作范式

### Fork 与克隆

```bash
# Fork 上游仓库（不立即克隆）
gh repo fork <upstream-owner>/<repo> --clone=false

# Fork 并克隆到本地
gh repo fork <upstream-owner>/<repo> --clone=true
```

### 分支开发、提交与推送

```bash
git clone https://github.com/<owner>/<repo>.git
cd <repo>

git checkout -b feat/my-change
# 修改代码并完成测试...
git status
git add <files>
git commit -m "feat: describe change concisely"
git push -u origin feat/my-change
```

### 创建与查看 Pull Request

```bash
gh pr create -R <upstream-owner>/<repo> \
  --title "feat: concise PR title" \
  --body "Summary of changes and verification results" \
  --base main

gh pr view --web
```

### 仓库检索与 Issue 管理

```bash
gh repo view <owner>/<repo>
gh search code "keyword" --repo <owner>/<repo>
gh issue list -R <owner>/<repo>
gh issue create -R <owner>/<repo> --title "Bug summary" --body "Steps to reproduce"
```

## 4. 传输排障提示

- 若单次 `git` 命令需要临时显式指定凭据助手而不改动全局配置：
  ```bash
  GIT_TERMINAL_PROMPT=0 git \
    -c credential.helper= \
    -c 'credential.helper=!gh auth git-credential' \
    ls-remote https://github.com/<owner>/<repo>.git HEAD
  ```
- 若遇到连接超时，优先检查本机网络与 `gh api rate_limit` 状态，再按单次命令范围排查代理环境变量，不要擅自修改用户的全局 Git 配置。
