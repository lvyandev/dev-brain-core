#!/usr/bin/env python3
"""Antigravity SessionStart hook for Dev Brain:
Resolves workspace `cwd` via `brain_bootstrap` in a single round-trip:
  - Exits `{}` immediately for secret/credential paths (`/.secure/`, `/secrets/`, `/.ssh/`, `/.gnupg/`, `/private-vault/`)
  - Routes personal projects to `domain=personal` and workspace repos (`~/Workspace/...`, `~/IdeaProjects/...`) to `domain=work` (`work/*`)
  - Injects strictly domain- & project-isolated open notes + top project rules
  - Fails silently with `{}` if unconfigured or unreachable
"""

from __future__ import annotations

import json
import os
import socket
import sys
import urllib.request
from pathlib import Path

LOCAL_SECRET_HINTS = (
    "/.secure/",
    "/secrets/",
    "/.ssh/",
    "/.gnupg/",
    "/private-vault/",
)

DEFAULT_MCP_URL = "http://127.0.0.1:3440/mcp/dev-brain"


def _load_config() -> dict:
    cfg_path = Path.home() / ".config" / "dev-brain" / "config.json"
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def load_url_and_key() -> tuple[str, str]:
    cfg = _load_config()
    url = os.environ.get("DEV_BRAIN_MCP_URL", "").strip() or str(cfg.get("url") or "").strip() or DEFAULT_MCP_URL
    key = os.environ.get("DEV_BRAIN_API_KEY", "").strip() or str(cfg.get("api_key") or "").strip()
    if not key:
        for raw_file in (
            os.environ.get("DEV_BRAIN_API_KEY_FILE", "").strip(),
            str(cfg.get("api_key_file") or "").strip(),
            str(Path.home() / ".config" / "dev-brain" / "api-key"),
        ):
            if raw_file:
                key_file = Path(os.path.expanduser(raw_file))
                if key_file.is_file():
                    key = key_file.read_text(encoding="utf-8", errors="replace").strip()
                    if key:
                        break
    return url, key


def main() -> int:
    try:
        raw_in = sys.stdin.read()
        ctx = json.loads(raw_in) if raw_in.strip() else {}
    except Exception:
        ctx = {}

    ws_paths = ctx.get("workspacePaths") or []
    cwd = (ws_paths[0] if ws_paths else "") or ctx.get("cwd") or ""
    probe = " ".join(ws_paths + [cwd]).replace("\\", "/").lower() + "/"
    if any(pat in probe for pat in LOCAL_SECRET_HINTS):
        print("{}")
        return 0

    url, key = load_url_and_key()
    if not key:
        print("{}")
        return 0

    host_name = socket.gethostname().split(".")[0]
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "brain_bootstrap", "arguments": {"cwd": cwd}},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "dev-brain-client/1.0",
            "Authorization": f"Bearer {key}",
            "X-Dev-Brain-Host": host_name,
            **({"X-Dev-Brain-Cwd": cwd} if cwd else {}),
        },
        method="POST",
    )

    sections: list[str] = []
    try:
        with urllib.request.urlopen(req, timeout=4.5) as resp:
            reply = json.loads(resp.read().decode("utf-8"))
        res = reply.get("result") or {}
        if res.get("isError"):
            print("{}")
            return 0
        content = res.get("content") or []
        boot = json.loads(content[0]["text"]) if content else {}
        if boot.get("isolated"):
            print("{}")
            return 0

        scope = boot.get("resolved_scope") or {}
        dom = boot.get("domain") or scope.get("domain") or "personal"
        proj = scope.get("project_id")
        default_shared = boot.get("default_shared_project_id") or "shared"
        default_work_shared = boot.get("default_work_shared_project_id") or "work/shared"
        notes = boot.get("open_notes") or []
        memories = boot.get("top_memories") or []
        skills = boot.get("cloud_skills") or []

        if proj:
            sections.append(
                f"Active `dev-brain` domain=`{dom}` | project=`{proj}` ({scope.get('label', proj)}) — strict dual-domain & project isolation active."
            )
        if notes:
            lines = [
                f"- [#{n['id']}] {(n.get('title') or n['content'])[:80].replace(chr(10), ' ')}"
                for n in notes[:3]
            ]
            sections.append("Recent open notes (<30d):\n" + "\n".join(lines))
        if proj and memories:
            mlines = [f"- [mem#{m['id']} {m['category']}] {m['content'][:120].replace(chr(10), ' ')}" for m in memories[:2]]
            sections.append(f"Core `{proj}` guardrails:\n" + "\n".join(mlines))
        if dom == "work":
            sections.append(
                f"Dev Brain (`dev-brain` MCP, work domain): pass `project_id=\"{proj or default_work_shared}\"` for `memory_search`/`memory_write`/`note_upsert`. "
                "Never store plaintext passwords in memory/Git or promote work items to personal KB."
            )
        else:
            sections.append(
                f"Dev Brain (`dev-brain` MCP, personal domain): cloud_skills={len(skills)}. "
                f"Call `memory_search`/`skill_get`/`kb_search` on demand when diving into specific modules (pass `project_id=\"{proj or default_shared}\"`)."
            )
    except Exception:
        print("{}")
        return 0

    msg = "<dev-brain-session-brief>\n" + "\n\n".join(sections) + "\n</dev-brain-session-brief>"
    print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
