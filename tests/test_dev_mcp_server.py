#!/usr/bin/env python3
"""Unit and HTTP integration tests for Dev Brain Server (OSS):
  - Dual-domain (`personal` | `work`) strict isolation + secret-path fail-closed gate
  - Segment-boundary ProjectRegistry resolution, Workspace auto-scoping, & legacy upgrade
  - Custom `DEV_BRAIN_WORK_ROOTS` configuration
  - Cross-domain guardrails on write/move/update/KB-promotion + cross-environment explicit search
  - Plaintext password rejection vs safe non-secret index preservation
  - `/internal/auto-recall` demand-driven recall, synonyms & privacy redaction
  - In-place `memory_update` / `restore_memories` & domain-scoped `user_profile` CRUD
  - Section-accurate `kb_upsert`, `kb-save`, `kb-diff`, promote & lossless `kb_rollback`
  - Web Console `loopback`, `token` (login/cookie/key-redirect/logout/401), and `disabled` modes
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import stat
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from dev_mcp_server import (
    ApiKeyVerifier,
    DevMCPApp,
    KBStore,
    MemoryStore,
    ProjectRegistry,
    load_server_overrides,
    make_handler,
)


class TestDevBrainServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        kb_dir = root / "kb"
        (kb_dir / "docs" / "infrastructure").mkdir(parents=True)
        (kb_dir / "rules").mkdir(parents=True)
        (kb_dir / "skills" / "deploy-checklist").mkdir(parents=True)
        (kb_dir / "skills" / "web-app-ops").mkdir(parents=True)

        (kb_dir / "docs" / "infrastructure" / "getting-started.md").write_text(
            "# 基础设施指南\n\n## 第一节\n\n默认运行端口 3440。\n\n## 第二节\n\n结尾段落。\n",
            encoding="utf-8",
        )
        (kb_dir / "rules" / "AGENTS.md").write_text("# L0 规范\n\n严格执行真实业务读回验证。\n", encoding="utf-8")
        (kb_dir / "skills" / "deploy-checklist" / "SKILL.md").write_text(
            "---\nname: deploy-checklist\ndescription: Docker deployment and backup checklist.\n---\n\n# Deploy Checklist\n",
            encoding="utf-8",
        )
        (kb_dir / "skills" / "web-app-ops" / "SKILL.md").write_text(
            "---\nname: web-app-ops\ndescription: Frontend release and CDN cache ops.\n---\n\n# Web App Ops\n",
            encoding="utf-8",
        )

        caller_keys_file = root / "caller-keys.json"
        caller_keys_file.write_text(
            json.dumps([{"id": "1", "name": "dev-laptop", "secret": "test-token-123"}]),
            encoding="utf-8",
        )

        self.mem = MemoryStore(str(root / "data" / "dev_memory.db"))
        self.registry = ProjectRegistry(str(root / "data" / "project_registry.json"))
        cfg = self.registry.get_config()
        self.registry.update_config(
            cfg["isolated_patterns"],
            list(cfg["projects"])
            + [
                {
                    "project_id": "acme/web-app",
                    "domain": "personal",
                    "label": "Acme Web App",
                    "patterns": ["/web-app", "\\web-app", "acme/web-app"],
                    "doc_patterns": ["web-app-ops", "web-app"],
                    "inherits_infra": False,
                },
                {
                    "project_id": "acme/api-service",
                    "domain": "personal",
                    "label": "Acme API Service",
                    "patterns": ["/api-service", "/projects/api-service", "acme/api-service"],
                    "doc_patterns": ["api-service"],
                    "inherits_infra": True,
                },
                {
                    "project_id": "acme/worker",
                    "domain": "personal",
                    "label": "Background Worker",
                    "patterns": ["/opt/worker", "/worker", "acme/worker"],
                    "doc_patterns": ["worker"],
                    "inherits_infra": True,
                },
            ],
        )
        self.kb = KBStore(str(kb_dir), str(root / "data" / "dev_kb.db"), registry=self.registry)
        self.verifier = ApiKeyVerifier(
            auth_mode="static",
            caller_keys_path=str(caller_keys_file),
            static_tokens={"test-token-123"},
            static_key_names={},
        )
        self.app = DevMCPApp(self.mem, self.kb, self.registry, self.verifier, panel_mode="loopback")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _call(
        self,
        tool: str,
        args: dict,
        path: str = "/mcp/dev-brain",
        token: str | None = "test-token-123",
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if extra_headers:
            headers.update(extra_headers)
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def _get_panel_token(self) -> str:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as r:
            html_doc = r.read().decode("utf-8")
        m = re.search(r'<meta name="dev-brain-token" content="([^"]+)">', html_doc)
        self.assertIsNotNone(m)
        return m.group(1)

    def _panel_get(self, path_and_query: str, token: str) -> tuple[int, dict]:
        sep = "&" if "?" in path_and_query else "?"
        url = f"http://127.0.0.1:{self.port}{path_and_query}{sep}_t={urllib.parse.quote(token)}"
        req = urllib.request.Request(url, headers={"Origin": "null"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())

    def _panel_post(self, path: str, token: str, payload: dict) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{self.port}{path}?_t={urllib.parse.quote(token)}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Origin": "null", "Content-Type": "text/plain; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_strict_project_isolation_and_zero_cross_contamination(self) -> None:
        self._call(
            "memory_write",
            {
                "project_id": "acme/web-app",
                "content": "前端发布脚本使用 scripts/deploy_cdn.py 上传静态包。",
                "importance": 95,
            },
        )
        self._call(
            "memory_write",
            {
                "project_id": "acme/worker",
                "content": "Worker 发布脚本必须先排空消息队列再重启进程。",
                "importance": 85,
            },
        )
        self._call(
            "memory_write",
            {
                "project_id": "shared",
                "content": "所有网关反代规则统一在 Caddyfile 维护。",
                "importance": 90,
            },
        )

        # 1. Searching from `/opt/worker` via X-Dev-Brain-Cwd MUST ONLY return acme/worker
        _, wk_resp = self._call(
            "memory_search",
            {"query": "发布脚本"},
            extra_headers={"X-Dev-Brain-Cwd": "/opt/worker"},
        )
        wk_hits = json.loads(wk_resp["result"]["content"][0]["text"])
        self.assertEqual(len(wk_hits), 1)
        self.assertEqual(wk_hits[0]["project_id"], "acme/worker")

        # 2. Unscoped search MUST NOT leak acme/web-app or acme/worker
        _, gen_resp = self._call("memory_search", {"query": "发布脚本"})
        gen_hits = json.loads(gen_resp["result"]["content"][0]["text"])
        self.assertEqual(gen_hits, [])

        # 3. Reading infra KB doc MUST NOT overlay acme/web-app memories
        _, kb_resp = self._call("kb_read", {"path": "docs/infrastructure/getting-started.md"})
        kb_doc = json.loads(kb_resp["result"]["content"][0]["text"])
        for ov in kb_doc["live_memory_overlays"]:
            self.assertEqual(ov["project_id"], "shared")

    def test_secret_path_gate_and_dual_domain_work_personal_isolation(self) -> None:
        # 1. Secret paths (`/.secure/`, `/secrets/`) MUST remain hard-blocked (`ISOLATED_BLOCKED`)
        _, blocked = self._call(
            "memory_write",
            {
                "project_id": "shared",
                "cwd": "/Users/dev/.secure/secrets",
                "content": "Attempted write from secret dir",
            },
        )
        self.assertTrue(blocked["result"]["isError"])
        self.assertIn("ISOLATED_BLOCKED", blocked["result"]["content"][0]["text"])

        req_sec = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/internal/auto-recall",
            data=json.dumps({"cwd": "/Users/dev/.secure/secrets", "query": "vault"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_sec, timeout=5) as r:
            sec_res = json.loads(r.read())
        self.assertTrue(sec_res["skipped"])
        self.assertTrue(sec_res["isolated"])

        # 2. Segment boundary safety & Workspace auto-scoping (`work/*` domain)
        token = self._get_panel_token()
        st_reg, reg_cfg = self._panel_get("/api/panel/registry", token)
        self.assertEqual(st_reg, 200)
        new_projs = list(reg_cfg["projects"]) + [
            {"project_id": "work/app-a", "domain": "work", "label": "App A", "patterns": ["/workspace/app-a", "work/app-a"]},
            {"project_id": "work/sdk_form", "domain": "work", "label": "SDK Form", "patterns": ["/workspace/sdk_form", "work/sdk_form"]},
            {"project_id": "work/sdk_form1", "domain": "work", "label": "SDK Form1", "patterns": ["/workspace/sdk_form1", "work/sdk_form1"]},
            {"project_id": "work/app-b", "domain": "work", "label": "App B", "patterns": ["/workspace/group-dir/app-b", "work/app-b"]},
        ]
        st_upd, _ = self._panel_post("/api/panel/registry", token, {"isolated_patterns": reg_cfg["isolated_patterns"], "projects": new_projs})
        self.assertEqual(st_upd, 200)

        for cwd, exp_dom, exp_pid in (
            ("/Users/dev/Workspace/app-a", "work", "work/app-a"),
            ("/Users/dev/Workspace/app-a-archives", "work", "work/app-a-archives"),
            ("/Users/dev/Workspace/sdk_form1", "work", "work/sdk_form1"),
            ("/Users/dev/Workspace/client-flutter-app", "work", "work/client-flutter-app"),
            ("/Users/dev/Workspace/group-dir/app-b", "work", "work/app-b"),
        ):
            st, r = self._panel_get(f"/api/panel/resolve-cwd?cwd={urllib.parse.quote(cwd)}", token)
            self.assertEqual(st, 200)
            self.assertEqual(r["domain"], exp_dom)
            self.assertEqual(r["project_id"], exp_pid)
            self.assertTrue(r["registered"])

        # 3. Store personal & work memories with overlapping keyword "测试发布"
        _, mw_work = self._call(
            "memory_write",
            {
                "cwd": "/Users/dev/Workspace/app-a",
                "project_id": "work/app-a",
                "content": "App-A 测试发布包地址 https://example.invalid/app/，测试账号 testuser01，密码托管于 secret-store entry work_appa_dev。",
                "category": "CONFIG_VALUES",
                "importance": 90,
            },
        )
        work_data = json.loads(mw_work["result"]["content"][0]["text"])
        work_mid = work_data["id"]
        self.assertEqual(work_data["domain"], "work")
        self.assertEqual(work_data["related_kb_candidates"], [])

        _, mw_personal = self._call(
            "memory_write",
            {
                "project_id": "acme/web-app",
                "content": "WebApp 测试发布脚本在 ~/web-app 使用 tools/publish.py。",
                "importance": 95,
            },
        )
        pers_mid = json.loads(mw_personal["result"]["content"][0]["text"])["id"]

        # 4. Plaintext password literals MUST be rejected
        _, bad_pw = self._call(
            "memory_write",
            {"project_id": "work/app-a", "content": "测试账号 testuser01，密码: Aa123456"},
        )
        self.assertTrue(bad_pw["result"]["isError"])
        self.assertIn("plaintext password literal", bad_pw["result"]["content"][0]["text"])

        # 5. Cross-domain write conflict MUST be blocked
        _, cross_w1 = self._call(
            "memory_write",
            {"cwd": "/Users/dev/Workspace/app-a", "project_id": "acme/web-app", "content": "leak test"},
        )
        self.assertTrue(cross_w1["result"]["isError"])
        self.assertIn("ISOLATED_BLOCKED", cross_w1["result"]["content"][0]["text"])

        _, cross_w2 = self._call(
            "memory_write",
            {"project_id": "acme/web-app", "content": "leak test"},
            extra_headers={"X-Dev-Brain-Cwd": "/Users/dev/Workspace/app-a"},
        )
        self.assertTrue(cross_w2["result"]["isError"])
        self.assertIn("ISOLATED_BLOCKED", cross_w2["result"]["content"][0]["text"])

        # 6. Cross-project search inside a domain MUST NEVER leak the other domain
        _, work_cross = self._call(
            "memory_search",
            {"query": "测试发布", "cross_project": True},
            extra_headers={"X-Dev-Brain-Cwd": "/Users/dev/Workspace/app-a"},
        )
        work_hits = json.loads(work_cross["result"]["content"][0]["text"])
        self.assertEqual([h["project_id"] for h in work_hits], ["work/app-a"])

        _, pers_cross = self._call(
            "memory_search",
            {"query": "测试发布", "cross_project": True},
            extra_headers={"X-Dev-Brain-Cwd": "/Users/dev/projects/web-app"},
        )
        pers_hits = json.loads(pers_cross["result"]["content"][0]["text"])
        self.assertEqual([h["project_id"] for h in pers_hits], ["acme/web-app"])

        # 7. Unscoped search MUST NOT leak work memories
        _, unscoped = self._call("memory_search", {"query": "testuser01"})
        self.assertEqual(json.loads(unscoped["result"]["content"][0]["text"]), [])

        # 8. Cross-environment explicit project_id read works when cwd arg is omitted
        _, home_lookup = self._call(
            "memory_search",
            {"query": "testuser01", "project_id": "work/app-a"},
            extra_headers={"X-Dev-Brain-Cwd": "/Users/dev/projects/web-app"},
        )
        hl_hits = json.loads(home_lookup["result"]["content"][0]["text"])
        self.assertEqual(len(hl_hits), 1)
        self.assertEqual(hl_hits[0]["project_id"], "work/app-a")

        # 9. Promoting / moving / updating work memory into personal/KB MUST be blocked
        _, prom_err = self._call(
            "memory_promote_to_kb",
            {"memory_ids": [work_mid], "target_path": "docs/infrastructure/getting-started.md"},
        )
        self.assertTrue(prom_err["result"]["isError"])
        _, move_err = self._call(
            "memory_move",
            {"ids": [work_mid], "target_project_id": "shared"},
        )
        self.assertTrue(move_err["result"]["isError"])
        _, up_err = self._call(
            "memory_update",
            {"id": work_mid, "project_id": "acme/web-app"},
        )
        self.assertTrue(up_err["result"]["isError"])

        # 10. Auto-recall works cleanly on both personal and work without cross-leaks
        req_work = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/internal/auto-recall",
            data=json.dumps({"cwd": "/Users/dev/Workspace/app-a", "query": "帮我看下测试发布账号是什么"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_work, timeout=5) as r:
            work_recall = json.loads(r.read())
        self.assertFalse(work_recall["skipped"])
        self.assertEqual(work_recall["domain"], "work")
        self.assertEqual(work_recall["project_id"], "work/app-a")
        self.assertIn("testuser01", work_recall["block"])
        self.assertNotIn("tools/publish.py", work_recall["block"])

        self._call(
            "memory_write",
            {"project_id": "acme/web-app", "content": "WebApp 会话刷新间隔为 120 秒。"},
        )
        req_web = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/internal/auto-recall",
            data=json.dumps({"cwd": "/Users/dev/projects/web-app", "query": "帮我看看会话刷新间隔是多少"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_web, timeout=5) as r:
            web_res = json.loads(r.read())
        self.assertFalse(web_res["skipped"])
        self.assertEqual(web_res["domain"], "personal")
        self.assertEqual(web_res["project_id"], "acme/web-app")
        self.assertIn("会话刷新间隔为 120 秒", web_res["block"])
        self.assertNotIn("testuser01", web_res["block"])

        # 11. Panel domain filters & candidate privacy
        st, cands = self._panel_get("/api/panel/candidates", token)
        self.assertEqual(st, 200)
        cand_ids = [c["id"] for c in cands["items"]]
        self.assertIn(pers_mid, cand_ids)
        self.assertNotIn(work_mid, cand_ids)
        st, w_page = self._panel_get("/api/panel/memories?cross_project=1&domain=work", token)
        self.assertEqual(st, 200)
        self.assertEqual([x["project_id"] for x in w_page["items"]], ["work/app-a"])

        # 12. User profile & notes domain isolation
        self._call("user_profile_update", {"action": "add", "domain": "work", "content": "工作项目交付前必须补充变更清单。"})
        self._call("user_profile_update", {"action": "add", "domain": "personal", "content": "个人项目操作遵循读回验收铁律。"})
        _, wp = self._call("user_profile_get", {}, extra_headers={"X-Dev-Brain-Cwd": "/Users/dev/Workspace/app-a"})
        wp_items = json.loads(wp["result"]["content"][0]["text"])
        self.assertEqual(len(wp_items), 1)
        self.assertEqual(wp_items[0]["domain"], "work")
        _, pp = self._call("user_profile_get", {}, extra_headers={"X-Dev-Brain-Cwd": "/Users/dev/projects/web-app"})
        pp_items = json.loads(pp["result"]["content"][0]["text"])
        self.assertEqual(len(pp_items), 1)
        self.assertEqual(pp_items[0]["domain"], "personal")

        self._call("note_upsert", {"cwd": "/Users/dev/Workspace/app-a", "content": "App-A Web 验收截屏"})
        self._call("note_upsert", {"content": "个人环境备份巡检"})
        _, wn = self._call("note_list", {}, extra_headers={"X-Dev-Brain-Cwd": "/Users/dev/Workspace/app-a"})
        wn_items = json.loads(wn["result"]["content"][0]["text"])
        self.assertEqual([x["project_id"] for x in wn_items], ["work/app-a"])
        _, pn = self._call("note_list", {}, extra_headers={"X-Dev-Brain-Cwd": "/Users/dev/projects/web-app"})
        pn_items = json.loads(pn["result"]["content"][0]["text"])
        self.assertEqual([x["project_id"] for x in pn_items], ["global"])

    def test_legacy_v1_project_registry_auto_upgrade_and_custom_work_roots(self) -> None:
        reg_path = Path(self.tmp.name) / "legacy_reg.json"
        reg_path.write_text(
            json.dumps(
                {
                    "isolated_patterns": ["/workspace/", "/custom-secret/"],
                    "projects": [{"project_id": "acme/web-app", "patterns": ["/web-app"]}],
                }
            ),
            encoding="utf-8",
        )
        reg = ProjectRegistry(str(reg_path))
        cfg = reg.get_config()
        self.assertEqual(cfg["schema_version"], 2)
        self.assertNotIn("/workspace/", cfg["isolated_patterns"])
        self.assertIn("/custom-secret/", cfg["isolated_patterns"])
        self.assertIn("/.secure/", cfg["isolated_patterns"])
        corp_res = reg.resolve(cwd="/Users/dev/Workspace/corp-demo")
        self.assertFalse(corp_res["isolated"])
        self.assertEqual(corp_res["domain"], "work")
        self.assertEqual(corp_res["project_id"], "work/corp-demo")
        custom_res = reg.resolve(cwd="/Users/dev/custom-secret/foo")
        self.assertTrue(custom_res["isolated"])

        # Custom DEV_BRAIN_WORK_ROOTS
        reg_custom = ProjectRegistry(str(Path(self.tmp.name) / "custom_roots.json"), work_roots="client-repos,work-projects")
        res_sub = reg_custom.resolve(cwd="/Users/dev/client-repos/billing-ui")
        self.assertEqual(res_sub["domain"], "work")
        self.assertEqual(res_sub["project_id"], "work/billing-ui")
        res_bare = reg_custom.resolve(cwd="/Users/dev/work-projects")
        self.assertEqual(res_bare["domain"], "work")
        self.assertEqual(res_bare["project_id"], "work/shared")

    def test_section_append_and_lossless_rollback(self) -> None:
        _, up = self._call(
            "kb_upsert",
            {
                "path": "docs/infrastructure/getting-started.md",
                "mode": "append_section",
                "section_heading": "## 第一节",
                "content": "- 新增第一节补充条目。",
                "reason": "test section insert",
            },
        )
        up_data = json.loads(up["result"]["content"][0]["text"])
        rev_id = up_data["revision_id"]

        _, rd = self._call("kb_read", {"path": "docs/infrastructure/getting-started.md", "include_live_memories": False})
        body = json.loads(rd["result"]["content"][0]["text"])["content"]
        self.assertLess(body.index("新增第一节补充条目"), body.index("## 第二节"))

        _, rb = self._call("kb_rollback", {"revision_id": rev_id})
        self.assertEqual(json.loads(rb["result"]["content"][0]["text"])["action"], "updated")

        _, rd2 = self._call("kb_read", {"path": "docs/infrastructure/getting-started.md", "include_live_memories": False})
        body2 = json.loads(rd2["result"]["content"][0]["text"])["content"]
        self.assertNotIn("新增第一节补充条目", body2)

    def test_panel_proxy_auth_and_sandbox_cors(self) -> None:
        tokens_b64 = base64.b64encode(json.dumps({"accent": "#5b5bd6", "bg": "#f5f6f8"}).encode()).decode()
        req_html = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/?theme=dark&tokens={tokens_b64}",
            headers={"X-Forwarded-For": "198.51.100.8"},
        )
        with urllib.request.urlopen(req_html, timeout=5) as r:
            self.assertEqual(r.status, 200)
            html_doc = r.read().decode("utf-8")
            self.assertIn("开发大脑", html_doc)
            self.assertIn('data-theme="dark"', html_doc)
            self.assertIn("--db-accent:#5b5bd6", html_doc)
            self.assertIn("mobile-cards", html_doc)
            self.assertIn("panel.css?v=", html_doc)
            self.assertIn("panel.js?v=", html_doc)
            m = re.search(r'<meta name="dev-brain-token" content="([^"]+)">', html_doc)
            self.assertIsNotNone(m)
            panel_token = m.group(1)

        for asset in ("/panel.css", "/panel.js", "/bridge.js", "/icon.svg"):
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{asset}", timeout=5) as r:
                self.assertEqual(r.status, 200)
                if asset == "/panel.css":
                    self.assertIn("no-store", r.headers.get("Cache-Control", ""))
                    css_text = r.read().decode("utf-8")
                    self.assertIn(".mobile-cards", css_text)
                    self.assertIn("@media (max-width: 640px)", css_text)

        req_opt = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/panel/overview",
            headers={"Origin": "null", "X-Forwarded-For": "198.51.100.8"},
            method="OPTIONS",
        )
        with urllib.request.urlopen(req_opt, timeout=5) as r:
            self.assertEqual(r.status, 204)
            self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), "null")

        req_unauth = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/panel/overview",
            headers={"X-Real-IP": "203.0.113.10"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req_unauth, timeout=5)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/panel/overview",
            headers={
                "Origin": "null",
                "X-Forwarded-For": "198.51.100.8",
                "X-Dev-Brain-Token": panel_token,
            },
        )
        with urllib.request.urlopen(req_ok, timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), "null")
            payload = json.loads(r.read())
            self.assertTrue(payload["ok"])

    def test_panel_token_mode_auth_lifecycle(self) -> None:
        self.app.panel_mode = "token"

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            # 1. Unauthenticated /panel returns login page (no panel token leaked)
            conn.request("GET", "/panel")
            r1 = conn.getresponse()
            body1 = r1.read().decode("utf-8")
            self.assertEqual(r1.status, 200)
            self.assertIn("登录控制台", body1)
            self.assertIn("/panel/login", body1)
            self.assertNotIn('meta name="dev-brain-token"', body1)

            # 2. Unauthenticated /api/panel/overview returns 401
            conn.request("GET", "/api/panel/overview")
            r2 = conn.getresponse()
            r2.read()
            self.assertEqual(r2.status, 401)

            # 3. POST /panel/login with invalid key returns 401
            conn.request(
                "POST",
                "/panel/login",
                body=urllib.parse.urlencode({"key": "wrong-key"}),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            r3 = conn.getresponse()
            body3 = r3.read().decode("utf-8")
            self.assertEqual(r3.status, 401)
            self.assertIn("Invalid API key", body3)

            # 4. POST /panel/login with valid API key sets HttpOnly cookie & redirects to /panel
            conn.request(
                "POST",
                "/panel/login",
                body=urllib.parse.urlencode({"key": "test-token-123"}),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            r4 = conn.getresponse()
            r4.read()
            self.assertEqual(r4.status, 303)
            self.assertEqual(r4.getheader("Location"), "/panel")
            set_cookie = r4.getheader("Set-Cookie") or ""
            self.assertIn("dev_brain_session=", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            session_cookie = set_cookie.split(";", 1)[0]

            # 5. Authenticated GET /panel renders full console with logout button
            conn.request("GET", "/panel", headers={"Cookie": session_cookie})
            r5 = conn.getresponse()
            body5 = r5.read().decode("utf-8")
            self.assertEqual(r5.status, 200)
            self.assertIn('meta name="dev-brain-token"', body5)
            self.assertIn("/panel/logout", body5)

            # 6. Authenticated GET /api/panel/overview via session cookie succeeds
            conn.request("GET", "/api/panel/overview", headers={"Cookie": session_cookie})
            r6 = conn.getresponse()
            data6 = json.loads(r6.read())
            self.assertEqual(r6.status, 200)
            self.assertTrue(data6["ok"])

            # 7. GET /panel?key=<valid> sets cookie & 302 redirects
            conn.request("GET", "/panel?key=test-token-123")
            r7 = conn.getresponse()
            r7.read()
            self.assertEqual(r7.status, 302)
            self.assertEqual(r7.getheader("Location"), "/panel")
            self.assertIn("dev_brain_session=", r7.getheader("Set-Cookie") or "")

            # 8. GET /panel?key=<invalid> returns 401
            conn.request("GET", "/panel?key=bad-key")
            r8 = conn.getresponse()
            r8.read()
            self.assertEqual(r8.status, 401)

            # 9. POST /panel/logout clears cookie
            conn.request("POST", "/panel/logout", headers={"Cookie": session_cookie})
            r9 = conn.getresponse()
            r9.read()
            self.assertEqual(r9.status, 303)
            self.assertIn("Max-Age=0", r9.getheader("Set-Cookie") or "")
        finally:
            conn.close()

    def test_panel_disabled_mode(self) -> None:
        self.app.panel_mode = "disabled"
        for path in ("/", "/panel", "/api/panel/overview"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5)
            self.assertEqual(ctx.exception.code, 404)
            ctx.exception.close()
        # Healthz and MCP remain active
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/healthz", timeout=5) as r:
            self.assertEqual(r.status, 200)
        st, _ = self._call("kb_stats", {})
        self.assertEqual(st, 200)

    def test_memory_update_restore_and_pagination_via_mcp_and_panel(self) -> None:
        token = self._get_panel_token()
        ids = []
        for idx in range(3):
            _, w = self._call(
                "memory_write",
                {
                    "project_id": "acme/web-app",
                    "content": f"WebApp 发布规范条目 #{idx}",
                    "category": "PROJECT_RULES",
                    "importance": 60 + idx * 10,
                },
            )
            ids.append(json.loads(w["result"]["content"][0]["text"])["id"])

        _, up = self._call(
            "memory_update",
            {
                "id": ids[0],
                "content": "API Service 路由约束修订版",
                "category": "ARCHITECTURE",
                "importance": 92,
                "tags": "routing,v2",
                "project_id": "acme/api-service",
            },
        )
        up_data = json.loads(up["result"]["content"][0]["text"])
        self.assertEqual(up_data["action"], "updated")
        self.assertEqual(up_data["project_id"], "acme/api-service")
        self.assertEqual(up_data["importance"], 92)

        st, p_up = self._panel_post(
            "/api/panel/memories",
            token,
            {
                "action": "update",
                "id": ids[1],
                "content": "WebApp 发布规范条目修订",
                "importance": 88,
                "category": "CONSTRAINTS",
                "tags": "web",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(p_up["category"], "CONSTRAINTS")

        st, arch = self._panel_post("/api/panel/memories", token, {"action": "archive", "ids": [ids[1]], "reason": "test"})
        self.assertEqual(st, 200)
        self.assertEqual(arch["archived"], 1)

        st, rest = self._panel_post("/api/panel/memories", token, {"action": "restore", "ids": [ids[1]]})
        self.assertEqual(st, 200)
        self.assertEqual(rest["restored"], 1)

        st, page1 = self._panel_get("/api/panel/memories?project_id=acme%2Fweb-app&limit=1&offset=0&sort=updated", token)
        self.assertEqual(st, 200)
        self.assertEqual(page1["total"], 2)
        self.assertTrue(page1["has_more"])
        st, page2 = self._panel_get("/api/panel/memories?project_id=acme%2Fweb-app&limit=1&offset=1&sort=updated", token)
        self.assertEqual(st, 200)
        self.assertFalse(page2["has_more"])

    def test_user_profile_and_notes_crud_via_panel(self) -> None:
        token = self._get_panel_token()
        st, add_res = self._panel_post(
            "/api/panel/user-profile",
            token,
            {"action": "add", "content": "输出保持简洁中文并附 file:// 链接", "category": "communication"},
        )
        self.assertEqual(st, 200)
        uid = add_res["id"]

        st, up_res = self._panel_post(
            "/api/panel/user-profile",
            token,
            {"action": "update", "id": uid, "content": "输出保持技术事实凝练表达", "category": "preference"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(up_res["action"], "updated")

        self._panel_post("/api/panel/user-profile", token, {"action": "archive", "id": uid})
        st, archived_list = self._panel_get("/api/panel/user-profile?status=archived", token)
        self.assertEqual([x["id"] for x in archived_list["items"]], [uid])

        self._panel_post("/api/panel/user-profile", token, {"action": "restore", "id": uid})
        st, active_list = self._panel_get("/api/panel/user-profile?status=active", token)
        self.assertIn(uid, [x["id"] for x in active_list["items"]])

        st, n_add = self._panel_post(
            "/api/panel/notes",
            token,
            {"action": "upsert", "project_id": "acme/api-service", "title": "初始标题", "content": "需要核查超时参数", "status": "pending"},
        )
        nid = n_add["id"]
        st, n_edit = self._panel_post(
            "/api/panel/notes",
            token,
            {"action": "upsert", "id": nid, "project_id": "acme/api-service", "title": "更新标题", "content": "已完成超时核查", "status": "pending"},
        )
        self.assertEqual(n_edit["action"], "updated")
        self._panel_post("/api/panel/notes", token, {"action": "dismiss", "ids": [nid], "status": "done"})
        st, closed_notes = self._panel_get("/api/panel/notes?status=done&project_id=acme%2Fapi-service", token)
        self.assertEqual(len(closed_notes["items"]), 1)
        self.assertEqual(closed_notes["items"][0]["title"], "更新标题")

        self._panel_post("/api/panel/notes", token, {"action": "restore", "ids": [nid]})
        st, open_notes = self._panel_get("/api/panel/notes?status=open&project_id=acme%2Fapi-service", token)
        self.assertEqual(open_notes["items"][0]["status"], "pending")

    def test_kb_save_diff_promote_doc_patterns_and_permissions(self) -> None:
        token = self._get_panel_token()
        _, m_doc = self._call("kb_read", {"path": "docs/infrastructure/getting-started.md"})
        self.assertEqual(json.loads(m_doc["result"]["content"][0]["text"])["owner_scope"], "shared")
        _, s_doc = self._call("kb_read", {"path": "skills/web-app-ops/SKILL.md"})
        self.assertEqual(json.loads(s_doc["result"]["content"][0]["text"])["owner_scope"], "acme/web-app")

        _, mw = self._call(
            "memory_write",
            {"project_id": "shared", "content": "所有服务脚本写入后须 chmod 0644。", "importance": 90},
        )
        mid = json.loads(mw["result"]["content"][0]["text"])["id"]
        st, cands = self._panel_get("/api/panel/candidates?project_id=shared", token)
        self.assertIn(mid, [c["id"] for c in cands["items"]])

        st, prom = self._panel_post(
            "/api/panel/promote",
            token,
            {
                "memory_ids": [mid],
                "target_path": "docs/infrastructure/getting-started.md",
                "section_heading": "## 第一节",
                "summary": "- 新增权限规范：0644",
                "archive_promoted": True,
            },
        )
        self.assertEqual(st, 200)
        rev1 = prom["kb_update"]["revision_id"]

        st, saved = self._panel_post(
            "/api/panel/kb-save",
            token,
            {
                "path": "docs/infrastructure/getting-started.md",
                "content": "# 基础设施指南\n\n## 第一节\n\n在线面板直编版本。\n",
                "reason": "panel edit check",
            },
        )
        self.assertEqual(st, 200)
        rev2 = saved["revision_id"]
        mode = stat.S_IMODE(os.stat(Path(self.tmp.name) / "kb" / "docs" / "infrastructure" / "getting-started.md").st_mode)
        self.assertEqual(mode, 0o644)

        st, diff_res = self._panel_get(f"/api/panel/kb-diff?revision_id={rev2}", token)
        self.assertEqual(st, 200)
        self.assertIn("在线面板直编版本", diff_res["diff"])
        self.assertTrue(diff_res["can_rollback"])
        self.assertNotEqual(rev1, rev2)

        st, _ = self._panel_post("/api/panel/kb-rollback", token, {"revision_id": rev2})
        self.assertEqual(st, 200)
        st, doc_now = self._panel_get("/api/panel/kb-doc?path=docs%2Finfrastructure%2Fgetting-started.md", token)
        self.assertIn("新增权限规范：0644", doc_now["content"])

    def test_demand_driven_recall_synonyms_hit_count_and_privacy(self) -> None:
        token = self._get_panel_token()
        st, g_res = self._panel_get("/api/panel/resolve-cwd?cwd=/Users/dev/projects/api-service", token)
        self.assertEqual(st, 200)
        self.assertEqual(g_res["project_id"], "acme/api-service")
        self.assertTrue(g_res["registered"])

        _, m1 = self._call(
            "memory_write",
            {
                "project_id": "acme/api-service",
                "content": "API Service 强约束：保持单向状态流与只读查询幂等。",
                "category": "PROJECT_RULES",
                "importance": 88,
            },
        )
        mid1 = json.loads(m1["result"]["content"][0]["text"])["id"]
        _, m2 = self._call(
            "memory_write",
            {
                "project_id": "acme/api-service",
                "content": "API Service 容器镜像默认通过 Docker Compose 启动。",
                "category": "CONFIG_VALUES",
                "importance": 65,
            },
        )
        mid2 = json.loads(m2["result"]["content"][0]["text"])["id"]

        def recall(payload: dict) -> dict:
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/internal/auto-recall",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.loads(r.read())

        t1 = recall({"cwd": "/Users/dev/projects/api-service", "query": "继续", "turn_index": 1})
        self.assertFalse(t1["skipped"])
        self.assertEqual(t1["mode"], "anchor")
        self.assertEqual(t1["memories_count"], 0)
        self.assertNotIn("保持单向状态流", t1["block"])

        t2_skip = recall({"cwd": "/Users/dev/projects/api-service", "query": "ok", "turn_index": 2})
        self.assertTrue(t2_skip["skipped"])

        t2_hit = recall({"cwd": "/Users/dev/projects/api-service", "query": "单向状态流怎么改", "turn_index": 2, "exclude_ids": []})
        self.assertFalse(t2_hit["skipped"])
        self.assertEqual(t2_hit["mode"], "incremental")
        self.assertIn(mid1, t2_hit["injected_ids"])
        self.assertIn("保持单向状态流", t2_hit["block"])

        t3_dedup = recall({"cwd": "/Users/dev/projects/api-service", "query": "单向状态流怎么改", "turn_index": 3, "exclude_ids": [mid1]})
        self.assertTrue(t3_dedup["skipped"])

        # Synonym query ("container") matches "容器 / Docker" via DOMAIN_SYNONYM_GROUPS
        t4_syn = recall({"cwd": "/Users/dev/projects/api-service", "query": "container 启动方式", "turn_index": 4, "exclude_ids": [mid1]})
        self.assertFalse(t4_syn["skipped"])
        self.assertIn(mid2, t4_syn["injected_ids"])

        st, mem_page = self._panel_get("/api/panel/memories?project_id=acme%2Fapi-service", token)
        self.assertEqual(st, 200)
        hits_by_id = {x["id"]: x["hit_count"] for x in mem_page["items"]}
        self.assertGreaterEqual(hits_by_id[mid1], 1)
        self.assertGreaterEqual(hits_by_id[mid2], 1)

        # Privacy: dev root unregistered cwd appears in insights, whereas Desktop/personal & Workspace NEVER appear
        for cwd in (
            "/Users/dev/projects/brand-new-repo",
            "/Users/dev/Desktop/personal-notes",
            "/Users/dev/Workspace/confidential-repo",
        ):
            recall({"cwd": cwd, "query": "init"})
        st, reg = self._panel_get("/api/panel/registry", token)
        self.assertEqual(st, 200)
        insight_cwds = [x["cwd"] for x in reg["unregistered_cwds"]]
        self.assertIn("/Users/dev/projects/brand-new-repo", insight_cwds)
        for c in insight_cwds:
            self.assertNotIn("confidential-repo", c)
            self.assertNotIn("Desktop", c)
            self.assertNotIn("personal-notes", c)

    def test_external_overrides_config_and_custom_bridge(self) -> None:
        ext_root = Path(self.tmp.name) / "ext_case"
        (ext_root / "kb" / "rules").mkdir(parents=True)
        (ext_root / "kb" / "docs" / "infrastructure").mkdir(parents=True)
        (ext_root / "kb" / "rules" / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
        (ext_root / "kb" / "docs" / "infrastructure" / "custom-app-ops.md").write_text("# Custom Ops\n", encoding="utf-8")

        ext_file = ext_root / "server_overrides.json"
        ext_file.write_text(
            json.dumps(
                {
                    "default_shared_project_id": "infra-core",
                    "default_shared_label": "Core Infrastructure",
                    "default_shared_aliases": ["infra-core", "shared", "shared-infra"],
                    "default_work_shared_project_id": "work/team-shared",
                    "default_work_shared_label": "Team Shared Work",
                    "default_work_shared_aliases": ["work/team-shared", "work/shared", "work-shared"],
                    "default_projects": [
                        {
                            "project_id": "infra-core",
                            "domain": "personal",
                            "label": "Core Infrastructure",
                            "patterns": ["infra-core", "shared"],
                            "doc_patterns": [],
                            "inherits_infra": True,
                        },
                        {
                            "project_id": "acme/custom-app",
                            "domain": "personal",
                            "label": "Custom App",
                            "patterns": ["/custom-app", "acme/custom-app"],
                            "doc_patterns": ["custom-app"],
                            "inherits_infra": True,
                        },
                    ],
                    "extra_domain_synonym_groups": [["k8s", "kubernetes", "集群编排"]],
                    "extra_secret_patterns": [
                        {"label": "custom master token", "pattern": r"CUSTOM_SECRET_[A-Za-z0-9]{8,}"}
                    ],
                    "extra_password_placeholder_words": ["vaultref"],
                    "panel_bridge_envelope": "hostApp",
                    "panel_brand_title": "Custom Hub",
                    "panel_footer_note": "Custom Footer Note",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        ext = load_server_overrides(ext_file)
        mem = MemoryStore(str(ext_root / "data" / "dev_memory.db"), ext_config=ext)
        reg = ProjectRegistry(str(ext_root / "data" / "project_registry.json"), ext_config=ext)
        kb = KBStore(str(ext_root / "kb"), str(ext_root / "data" / "dev_kb.db"), registry=reg, ext_config=ext)
        verifier = ApiKeyVerifier(auth_mode="static", static_tokens={"ext-tok"})
        app = DevMCPApp(mem, kb, reg, verifier, panel_mode="loopback", ext_config=ext)

        # 1. Alias mapping & bare work root resolution use overrides
        self.assertEqual(reg.resolve(explicit_project_id="shared")["project_id"], "infra-core")
        self.assertEqual(reg.resolve(explicit_project_id="work/shared")["project_id"], "work/team-shared")
        self.assertEqual(reg.resolve(cwd="/Users/dev/Workspace")["project_id"], "work/team-shared")
        self.assertEqual(kb.owner_project_for_doc("docs/infrastructure/custom-app-ops.md"), "acme/custom-app")

        # 2. Extra secret pattern & placeholder word
        with self.assertRaises(ValueError):
            mem.write_memory("infra-core", "Token is CUSTOM_SECRET_12345678")
        ok_mem = mem.write_memory("infra-core", "集群编排由 kubeadm 管理，password: vaultref。")
        self.assertEqual(ok_mem["project_id"], "infra-core")

        # 3. Extra synonym expansion ("k8s" -> "集群编排") + bootstrap defaults
        _, s_resp = app.handle_rpc(
            "brain",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "memory_search", "arguments": {"query": "k8s"}}},
            caller_name="tester",
        )
        hits = json.loads(s_resp["result"]["content"][0]["text"])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["project_id"], "infra-core")

        boot = app.build_bootstrap(cwd="/Users/dev/Workspace")
        self.assertEqual(boot["default_shared_project_id"], "infra-core")
        self.assertEqual(boot["default_work_shared_project_id"], "work/team-shared")

        # 4. Panel HTML & /bridge.js reflect overrides
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/panel", timeout=5) as r:
                html_doc = r.read().decode("utf-8")
            self.assertIn("Custom Hub", html_doc)
            self.assertIn("Custom Footer Note", html_doc)
            self.assertIn("infra-core", html_doc)
            self.assertIn("work/team-shared", html_doc)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/bridge.js", timeout=5) as r:
                bridge_js = r.read().decode("utf-8")
            self.assertIn('const ENVELOPE = "hostApp"', bridge_js)
            self.assertIn("window.devBrainBridge", bridge_js)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_bearer_verify_auth_mode_and_caller_keys_mapping(self) -> None:
        verify_calls: list[str] = []

        class MockAuthHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                auth = self.headers.get("Authorization", "")
                verify_calls.append(auth)
                if auth == "Bearer gw-secret-mac":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"data":[]}')
                else:
                    self.send_response(401)
                    self.end_headers()

        auth_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockAuthHandler)
        auth_thread = threading.Thread(target=auth_srv.serve_forever, daemon=True)
        auth_thread.start()

        case_root = Path(self.tmp.name) / "bearer_case"
        (case_root / "kb" / "rules").mkdir(parents=True)
        (case_root / "kb" / "rules" / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
        keys_file = case_root / "caller-keys.json"
        keys_file.write_text(json.dumps([{"id": "k1", "name": "laptop-m1", "secret": "gw-secret-mac"}]), encoding="utf-8")

        mem = MemoryStore(str(case_root / "data" / "dev_memory.db"))
        reg = ProjectRegistry(str(case_root / "data" / "project_registry.json"))
        kb = KBStore(str(case_root / "kb"), str(case_root / "data" / "dev_kb.db"), registry=reg)
        verifier = ApiKeyVerifier(
            auth_mode="bearer_verify",
            verify_url=f"http://127.0.0.1:{auth_srv.server_address[1]}/v1/models",
            caller_keys_path=str(keys_file),
            ttl_seconds=60,
        )
        self.assertEqual(verifier.auth_mode, "bearer_verify")
        self.assertEqual(ApiKeyVerifier(auth_mode="upstream").auth_mode, "bearer_verify")
        app = DevMCPApp(mem, kb, reg, verifier, panel_mode="disabled")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()

        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/mcp/dev-brain"
            payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "kb_stats", "arguments": {}}}).encode("utf-8")

            # 1. Invalid token -> 401
            bad_req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json", "Authorization": "Bearer bad-tok"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=5)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            # 2. Valid token twice -> passes both times, hits upstream once due to cache, maps caller_name="laptop-m1"
            for _ in range(2):
                ok_req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json", "Authorization": "Bearer gw-secret-mac"}, method="POST")
                with urllib.request.urlopen(ok_req, timeout=5) as r:
                    self.assertEqual(r.status, 200)
            self.assertEqual(verify_calls.count("Bearer gw-secret-mac"), 1)
            logs = mem.recent_logs(limit=5)
            self.assertEqual(logs[0]["caller_name"], "laptop-m1")
        finally:
            srv.shutdown()
            srv.server_close()
            auth_srv.shutdown()
            auth_srv.server_close()

    def test_quiet_http_server_suppresses_disconnect_errors(self) -> None:
        import contextlib
        import errno
        import io
        from dev_mcp_server import QuietThreadingHTTPServer

        class DummyHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

        srv = QuietThreadingHTTPServer(("127.0.0.1", 0), DummyHandler)
        try:
            for exc_cls in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    try:
                        raise exc_cls("client disconnected")
                    except OSError:
                        srv.handle_error(None, ("127.0.0.1", 12345))
                self.assertEqual(buf.getvalue(), "")

            buf_errno = io.StringIO()
            with contextlib.redirect_stderr(buf_errno):
                try:
                    raise OSError(errno.EPIPE, "broken pipe")
                except OSError:
                    srv.handle_error(None, ("127.0.0.1", 12345))
            self.assertEqual(buf_errno.getvalue(), "")

            buf_real = io.StringIO()
            with contextlib.redirect_stderr(buf_real):
                try:
                    raise RuntimeError("unexpected boom")
                except RuntimeError:
                    srv.handle_error(None, ("127.0.0.1", 12345))
            self.assertIn("unexpected boom", buf_real.getvalue())
        finally:
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
